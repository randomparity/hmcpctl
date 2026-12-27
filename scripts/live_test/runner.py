"""Live integration test runner: HMC MCP tools against real hardware.

Calls the tools through the in-process FastMCP client against the HMC named by
the configuration. Results print to stdout as they complete and are written to
a JSON document on exit.

This mutates a managed system. The procedure is docs/live-testing.md: run
`scripts/live_test_preflight.py` to see what a selection will touch,
`scripts/live_{round2,vmedia,sriov,dedicated,bare_cec,profiles,users,vios_backup,pcm,
lpar_config,lpar_power,storage,vmedia_media_change}.py` to dispatch one arm,
`scripts/live_test_evidence.py` to produce a citable matrix, and
`scripts/live_test_recovery.py` afterwards to confirm nothing is stranded.

Usage:
    uv run --no-sync python scripts/live_test_runner.py [SUBTASK] [options]

`--no-sync` is required: a bare `uv run` prunes the `app` extra and the runner
stops importing (AGENTS.md).

Registered subtasks span 0 through 78; 26 to 36 are other arms' row ids.
Of those, `dedicated-core` alone also dispatches 29, the release's adapter reads.
Subtask 41 runs its release cycle in `lpar-power-core` and its provisioned one in `lpar-power`.
Subtask 40 runs its release disk cycle in `storage-core`, the one through attach-disk in
`storage-attach`, and both in `storage`.
ST53–ST59, ST61, ST64, ST65, ST66, ST67, ST70, ST71, ST72, ST73, ST74, ST75, ST76, ST77 and ST78 require named groups and are excluded from default and all selections.
Subtasks 9, 11, 37, 38, 39, 40, 41, 42, 45, 46, 71, 72, 73 and 74 SKIP outside their
own `network` (9 also in `network-core`), `users`, `vios-backup`, `pcm`, `lpar-config`, `storage`
(40 also in `storage-core` and `storage-attach`) and `lpar-power`,
`partition-profile-contract`, `partition-profiles`, `vmedia-media-change` and `provision-boot` groups (72 also in the
`native-ubuntu-boot-started` and `native-rocky-boot-started` groups, and 42 also
in `vg-if-match`, 73 in `logical-workflow`, and 74 in `lpar-vscsi-client`). A bare
number runs that one subtask; `--group NAME` runs one arm. Results go to `test-results-<group>.json`, or `test-results-round2.json`
for a bare or whole-suite run, unless
`--results-file` names another path. That path must be git-ignored.

Pre-run requirement: HMC credentials, from the environment, a `config.toml`
profile in the platform config directory, or a local .env file. That directory
is `~/.config/hmcpctl` on Linux and `~/Library/Application Support/hmcpctl` on
macOS. The runner never creates or patches .env: when credentials are absent,
it exits with manual configuration instructions.

HMC_SCHEMA_VERSION is not among them. It is opt-in and unset by default
(`src/hmcpctl/config.py`), and where it lands is per call site rather than per
HTTP method: UOM requests carry `X-HMC-Schema-Version` unless their own call
site passes `include_schema_version=False` (issue #96 — grep that flag under
`src/hmcpctl/client/` for the current set, which no list here can track), every
`/rest/api/web/` request carries it (issue #99), and requests that build their
own headers never carry it — including `submit_job`, so the job path every
power operation takes is unaffected either way. A run therefore starts with or
without it. `docs/compatibility.md` is the full account.

The run header prints the resolved value, including `(not set)`, to stdout, and
the results document records the same string as `run.schema_version`. Every
emitted observation records it too, as `schema_version` (ADR 0186); a value that
field's grammar cannot hold is warned about at startup and writes no observations.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import threading
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from capability_evidence import schema as capability_schema
from fastmcp import Client

from hmcpctl.authorization.access_policy import DEFAULT_CONNECTION_TOKEN
from hmcpctl.cli_commands.legacy_policy import compile_legacy_policy
from hmcpctl.config import HMCConfig, env_var_value
from hmcpctl.server import TOOL_SECURITY, _gates, create_mcp
from hmcpctl.server_tools.command import configure_arbitrary_command_tool
from live_test import config as live_config
from live_test import evidence, private_files, profile_evidence, scenario_validation
from live_test.arms import (
    dedicated_pcie,
    lpar_power,
    network,
    partition_profiles,
    vmedia,
)
from live_test.arms.accelerator_qos import exercise_accelerator_qos
from live_test.arms.bare_cec import exercise_bare_cec
from live_test.arms.connectivity import inventory_connectivity
from live_test.arms.creation_memory import exercise_creation_memory
from live_test.arms.creation_memory_layout import exercise_creation_memory_layout
from live_test.arms.dedicated_pcie import exercise_dedicated_pcie_assignment
from live_test.arms.detach_probe import exercise_detach_probe
from live_test.arms.escape_hatch import exercise_cli_escape_hatch
from live_test.arms.logical_workflow import exercise_logical_workflow
from live_test.arms.lpar import (
    exercise_lpar_lifecycle,
    mutate_lpar_properties,
    restore_lpar_baseline,
)
from live_test.arms.lpar_affinity_group import exercise_lpar_affinity_group
from live_test.arms.lpar_config import (
    exercise_lpar_config,
    exercise_lpar_reporting,
    exercise_lpar_settings,
)
from live_test.arms.lpar_hardware_memory import exercise_lpar_hardware_memory
from live_test.arms.lpar_linux_roles import exercise_lpar_linux_roles
from live_test.arms.lpar_physical_io import exercise_lpar_physical_io
from live_test.arms.lpar_power import exercise_lpar_power
from live_test.arms.lpar_reconfigure import exercise_lpar_reconfigure
from live_test.arms.lpar_security_policy import exercise_lpar_security_policy
from live_test.arms.lpar_vscsi_client import exercise_lpar_vscsi_client
from live_test.arms.lpar_vtpm import exercise_lpar_vtpm
from live_test.arms.memory_move import exercise_memory_move
from live_test.arms.memory_quantities import exercise_memory_quantities
from live_test.arms.memory_statistics import (
    exercise_memory_statistics,
    private_destination,
)
from live_test.arms.metrics import (
    exercise_pcm_preferences,
    inspect_metrics_jobs,
    inspect_metrics_templates,
)
from live_test.arms.network import inventory_network, mutate_virtual_networking
from live_test.arms.paging_switchover import exercise_paging_switchover
from live_test.arms.partition_processor_pool import exercise_partition_processor_pool
from live_test.arms.processor_move import exercise_processor_move
from live_test.arms.processor_pool import exercise_processor_pool
from live_test.arms.processor_quantities import exercise_processor_quantities
from live_test.arms.processor_sharing_weight import exercise_processor_sharing_weight
from live_test.arms.product_netboot import exercise_product_netboot
from live_test.arms.profile_contract_run import (
    exercise as exercise_profile_contract,
)
from live_test.arms.profiles import exercise_backup_artifacts, inventory_lpar_profiles
from live_test.arms.provision_boot import exercise_provision_boot
from live_test.arms.provisioning import (
    exercise_storage_provisioning,
    validate_provisioning_dry_run,
)
from live_test.arms.sriov import exercise_sriov_assignment
from live_test.arms.storage import inventory_storage
from live_test.arms.storage_lifecycle import (
    ATTACH_GROUP,
    CORE_GROUP,
    CORE_TASKS,
    DISK_INCOMPLETE,
    ROUTE_RESULTS,
    ROUTES,
    disk_lifecycle_complete,
    exercise_disk_lifecycle,
    route_complete,
)
from live_test.arms.storage_resize import exercise_vdisk_resize
from live_test.arms.storage_volume_group import exercise_volume_group
from live_test.arms.system_profiles import exercise_system_profiles
from live_test.arms.users import exercise_users, inventory_users
from live_test.arms.vios_backup import exercise_vios_backup
from live_test.arms.vmedia import (
    vmedia_boot_verification,
    vmedia_bootstrap_and_create_repo,
    vmedia_mapping_crossvalidation,
    vmedia_mount_unmount,
    vmedia_short_repo_lifecycle,
    vmedia_teardown,
    vmedia_upload_iso,
)
from live_test.arms.vmedia_media_change import vmedia_media_change
from live_test.artifacts import LiveTestArtifacts, decode_artifacts
from live_test.config import LiveTestConfig, decode_saved_config, hmc_identity
from live_test.http_fixture import IsoHttpServer
from live_test.inventory import (
    ROUND2_CORE,
    ROUND2_RESULT,
    ROUND2_TASKS,
    capture_lpar_baseline,
)
from live_test.observation import (
    SCENARIO_ID,
    Assertion,
    CallFailure,
    ExpectedOutcome,
    classify_failure,
    grade_assertions,
    plain_data,
)
from live_test.redaction import redact_failure_data, redact_failure_text

# ---------------------------------------------------------------------------
# Pre-run guard: HMC credentials must resolve before the first dispatch
# ---------------------------------------------------------------------------


#: The `HMC_*` names whose reader folds their casing: `HMCConfig`'s own fields,
#: and only those. `HMC_PROFILE` and a profile's `password_env` target carry the
#: prefix but are looked up in `os.environ` directly (see the "Variable names are
#: matched without regard to case" section of docs/environment-variables.md), so
#: treating a `hmc_profile` export as already-set would suppress the `.env` line
#: spelling it canonically while nothing ever read the variant.
#:
#: Held folded **down**, and matched that way below, because that is the relation
#: pydantic-settings uses and the one `env_var_value` looks names up with. Over
#: Unicode the two directions are different relations: `hmc_ssh_Key_file`
#: lowers onto `ssh_key_file` and so is a name the loader reads, while its
#: upper-fold is not `HMC_SSH_KEY_FILE` — an upper-cased gate would miss it, fall
#: through to the exact-case test, and re-open the `.env`-outranks-the-export
#: inversion for exactly the names this set exists to cover.
_FOLDED_ENV_NAMES = frozenset(
    f"hmc_{field.lower()}" for field in HMCConfig.model_fields
)


def _already_set(name: str) -> bool:
    """Return whether *name* is already set using HMCConfig's case-insensitive lookup."""
    if name.lower() in _FOLDED_ENV_NAMES:
        return env_var_value(name) is not None
    return name in os.environ


def _admitted_setting(key: str) -> bool:
    return (
        key.lower() in _FOLDED_ENV_NAMES
        or key
        in {
            "HMC_PROFILE",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "LIVE_TEST_ENV_HMC_RELEASE",
            "LIVE_TEST_ENV_HARDWARE_FAMILY",
        }
        or key in LiveTestConfig._CONFIG_FIELDS
        or key in LiveTestConfig._OPTIONAL_CONFIG_FIELDS
    )


_run_lock = threading.Lock()
_active_runs = 0
_environment_writer = False


@contextmanager
def _run_environment(*, publish: bool):
    """Explicit runs may share the ambient environment; file-derived settings need exclusive use."""
    global _active_runs, _environment_writer
    with _run_lock:
        admitted = not _environment_writer and (not publish or _active_runs == 0)
        if admitted:
            _active_runs += 1
            _environment_writer = publish
    if not admitted:
        print("Another live runner invocation is active. Wait for it to finish.")
        yield None
        return
    added: dict[str, str] = {}
    try:
        yield added
    finally:
        try:
            for key, value in added.items():
                if os.environ.get(key) == value:
                    del os.environ[key]
        finally:
            with _run_lock:
                _active_runs -= 1
                _environment_writer = False


def _bootstrap_config(
    added: dict[str, str] | None = None, *, presence: dict[str, bool] | None = None
) -> HMCConfig | None:
    """Resolve the selected profile and compose one environment for every live caller."""
    from hmcpctl.config import (
        ConfigError,
        NoProfileSelectedError,
        _MissingProfilePassword,
        _resolved_profile_fields,
        config_dir,
    )

    try:
        shared = live_config.inputs(live_config.ENV_FILE)
        document = shared.document
        supplement = {}
        for _, key, value in shared.entries or ():
            supplement.setdefault(key, value)
        selected = os.environ.get("HMC_PROFILE", supplement.get("HMC_PROFILE"))
        missing_password = False
        try:
            profile = _resolved_profile_fields(
                document.data,
                document.path,
                selected,
                supplementary_passwords=supplement,
            )
        except NoProfileSelectedError:
            profile = {}
        except _MissingProfilePassword as error:
            missing_password = True
            profile = error.identity
        pending = {
            f"HMC_{name.upper()}": value
            for name, value in profile.items()
            if name in HMCConfig.model_fields and value is not None
        }
        folded = {key.lower() for key in pending}
        for key, value in supplement.items():
            if _admitted_setting(key) and not (
                key.lower() in _FOLDED_ENV_NAMES and key.lower() in folded
            ):
                pending[key] = value
                folded.add(key.lower())
        updates = {
            key: value for key, value in pending.items() if not _already_set(key)
        }
        fields: dict[str, Any] = {
            key[4:].lower(): value
            for key, value in updates.items()
            if key.lower() in _FOLDED_ENV_NAMES
        }
        effective = HMCConfig(**fields)
        if presence is not None:
            presence.update(
                HMC_HOST=bool(effective.host),
                HMC_USER=bool(effective.user),
                HMC_PASSWORD=not missing_password and bool(effective.password),
            )
        if missing_password:
            print(
                "Could not resolve the selected profile password. Check its named password setting."
            )
            return None
        try:
            effective.validate_credentials()
        except ValueError as error:
            print(
                f"{error}. Configure {config_dir() / 'config.toml'} or the private live environment."
            )
            return None
        for key in updates:
            if key.lower() in _FOLDED_ENV_NAMES:
                value = getattr(effective, key[4:].lower())
                if isinstance(value, bool):
                    updates[key] = str(value).lower()
                else:
                    updates[key] = "" if value is None else str(value)
        if any("\0" in val for val in updates.values()):
            raise ValueError("Invalid control character in the live environment")
        if added is not None:
            added.update(updates)
        os.environ.update(updates)
    except live_config.LiveInputError as error:
        print(error)
        return None
    except (ConfigError, OSError, ValueError):
        print(
            "Could not load the live connection. Check the selected profile, its named password and the private live settings."
        )
        return None
    return effective


#: Stand-in for an argument whose value is not knowable without running the
#: scenario. The static dispatch guard checks the types it *can* resolve and
#: passes over the rest rather than guessing at them.
UNRESOLVED_ARGUMENT: Any = object()

#: JSON-schema type name to the Python types that satisfy it. `number` admits
#: `int` under the PEP 484 numeric tower; `bool` is excluded from both numeric
#: entries because it is an `int` subclass and would otherwise pass as a
#: quantity.
_SCHEMA_TYPES: Mapping[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list, tuple),
    "object": (dict,),
    "null": (type(None),),
}


#: Schema keys that carry no constraint on a value's type. A property holding
#: only these admits anything, so reading no type from it is the right answer
#: rather than a gap.
_UNCONSTRAINING_KEYS = frozenset(
    {"description", "default", "title", "examples", "deprecated", "readOnly"}
)


def _declared_types(schema: Mapping[str, Any]) -> tuple[str, ...]:
    """The JSON-schema type names one property accepts.

    An optional parameter is served as `anyOf[{type: T}, {type: null}]` rather
    than a bare `type`, so both spellings have to be read to see `T` at all.
    """
    declared = schema.get("type")
    if isinstance(declared, str):
        return (declared,)
    if isinstance(declared, list):
        return tuple(entry for entry in declared if isinstance(entry, str))
    return tuple(
        name
        for branch in schema.get("anyOf") or ()
        if isinstance(branch, Mapping)
        for name in _declared_types(branch)
    )


def _type_problem(
    tool: str, name: str, value: Any, schema: Mapping[str, Any]
) -> str | None:
    """Report a supplied value whose Python type no declared schema type admits."""
    if value is UNRESOLVED_ARGUMENT:
        return None
    declared = _declared_types(schema)
    accepted = tuple(
        accepted_type
        for declared_name in declared
        for accepted_type in _SCHEMA_TYPES.get(declared_name, ())
    )
    if not accepted:
        if schema.keys() - _UNCONSTRAINING_KEYS:
            # The property constrains something this guard cannot read — `$ref`,
            # `allOf`, `oneOf`, `const`, a bare `enum`. Staying quiet would
            # disable the check for that argument with nothing to show for it,
            # which is the failure mode the guard exists to prevent, so say so.
            return (
                f"{tool}: {name} has a schema shape this guard cannot read: "
                f"{sorted(schema.keys() - _UNCONSTRAINING_KEYS)}"
            )
        # A property with no constraints at all admits anything, so nothing to check.
        return None
    if isinstance(value, bool) and bool not in accepted:
        # `bool` is an `int` subclass, so a plain isinstance check would admit it
        # wherever a quantity is declared and report `True` as a capacity of 1.
        return f"{tool}: {name} expects {' or '.join(declared)}, got bool"
    if isinstance(value, accepted):
        return None
    return f"{tool}: {name} expects {' or '.join(declared)}, got {type(value).__name__}"


def _dispatch_problems(
    tool: str,
    arguments: Iterable[str] | Mapping[str, Any],
    schemas: Mapping[str, Mapping[str, Any]],
) -> tuple[str, ...]:
    """Report every way a dispatch disagrees with the tool's served input schema.

    Passing a mapping also checks each supplied value's type, which is what
    catches a scenario handing a tool an `int` where it declares a `str`. Names
    alone are accepted so a caller that has no values can still check those.
    """
    schema = schemas.get(tool)
    if schema is None:
        return (f"{tool} is not a registered tool",)
    properties = schema.get("properties") or {}
    values: Mapping[str, Any] = (
        arguments
        if isinstance(arguments, Mapping)
        else dict.fromkeys(arguments, UNRESOLVED_ARGUMENT)
    )
    supplied = list(values)
    problems = [
        f"{tool}: unknown argument {name}"
        for name in supplied
        if name not in properties
    ]
    problems += [
        f"{tool}: missing required argument {name}"
        for name in schema.get("required") or ()
        if name not in supplied
    ]
    problems += [
        problem
        for name, value in values.items()
        if name in properties
        and (problem := _type_problem(tool, name, value, properties[name])) is not None
    ]
    return tuple(problems)


def _result_for(status: str) -> str:
    """Map a printed status to its result vocabulary entry.

    None of the three promotes; ``passed`` is reachable only through
    :meth:`RunState.record_verified`.
    """
    if status == "FAIL":
        return "failed"
    if status == "SKIP":
        return "skipped"
    return "observed"


def _observation_id(subtask: int, tool: str) -> str:
    """Derive an observation id from the recording site's subtask and tool."""
    return f"st{subtask}-{tool.split(' (')[0].replace('_', '-')}"


@dataclass
class RunState:
    """Mutable output owned by a single invocation of the live runner."""

    config: LiveTestConfig = field(default_factory=LiveTestConfig)
    artifacts: LiveTestArtifacts = field(default_factory=LiveTestArtifacts)
    results: list[dict[str, Any]] = field(default_factory=list)
    observations: list[dict[str, Any]] = field(default_factory=list)
    schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    iso_http_server: IsoHttpServer = field(default_factory=IsoHttpServer)
    # The `--group` this run was dispatched with; a system-wide step gates on it.
    group: str | None = None
    hmc_config: HMCConfig | None = None
    checkpoint: Callable[[], None] | None = None
    dlpar_attempt: dict[str, Any] | None = None
    dlpar_documents: dict[str, dict[str, Any]] = field(default_factory=dict)
    st42_result: str | None = None
    st42_output_owner: str | None = None
    creation_memory_invocation: str | None = None
    creation_memory_layout_invocation: str | None = None
    # Whether ST16 confirmed the VIOS, the partition and the repository in this process;
    # None when it did not run.
    vmedia_targets_confirmed: bool | None = None
    # A media repository create of this process returned PASS.
    vmedia_created_here: bool = False

    async def call(
        self,
        client: Client,
        tool: str,
        *,
        expected: Sequence[ExpectedOutcome] = (),
        **kwargs: Any,
    ) -> tuple[str, Any]:
        """Call a tool; normalize successful data and retain structured failures."""
        # FastMCP would reject an invalid dispatch anyway; checking here is what
        # gives the failure a stable reason instead of a pydantic rendering, and
        # keeps a harness defect from ever reaching the real HMC.
        scenario_validation.validate_expected_dispatch(tool, expected)
        problems = (
            _dispatch_problems(tool, kwargs, self.schemas) if self.schemas else ()
        )
        if problems:
            return "FAIL", CallFailure(
                "InvalidDispatch", "; ".join(problems), "", None, False
            )
        try:
            result = await client.call_tool(tool, kwargs)
            if hasattr(result, "data") and result.data is not None:
                return "PASS", plain_data(result.data)
            if hasattr(result, "content"):
                parts = [
                    str(block.text) if hasattr(block, "text") else str(block)
                    for block in result.content
                ]
                text = "\n".join(parts)
            else:
                text = str(result)
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                data = text
            return "PASS", data
        except Exception as exc:  # noqa: BLE001 - the harness records any tool failure as a FAIL row; totality is the contract
            return "FAIL", classify_failure(exc)

    def record(
        self,
        subtask: int,
        tool: str,
        status: str,
        data: Any,
        note: str = "",
        *,
        result: str | None = None,
    ) -> None:
        """Append and print one result entry.

        `result` is supplied only by `record_verified`, the one path that can
        reach `passed`. Passing it in keeps the row and its verdict written
        together, rather than patching `results[-1]` after the fact where any
        later change to how rows are appended would retarget the patch.
        """
        if isinstance(data, CallFailure):
            # Only the message is persisted: the traceback text stays on the
            # ``CallFailure`` for the caller that classifies it, and never reaches
            # the results document, whose redaction pass reads string leaves.
            safe_data: Any = redact_failure_text(data.message)
        else:
            if is_dataclass(data) and not isinstance(data, type):
                data = plain_data(data)
            safe_data = redact_failure_data(data) if status == "FAIL" else data
        entry = {
            "subtask": subtask,
            "tool": tool,
            "status": status,
            "result": result or _result_for(status),
            "timestamp": datetime.now(UTC).isoformat(),
            "note": note,
            "data": (
                safe_data
                if isinstance(safe_data, (dict, list))
                else str(safe_data)[:2000]
            ),
        }
        self.results.append(entry)
        icon = "✅" if status == "PASS" else ("⚠️" if status == "SKIP" else "❌")
        note_str = f" — {note}" if note else ""
        print(f"  {icon} ST{subtask} {tool}{note_str}")
        if status == "FAIL":
            print(f"     ERROR: {str(safe_data)[:300]}")

    def skip(self, subtask: int, tool: str, reason: str) -> None:
        """Record a skipped operation."""
        self.record(subtask, tool, "SKIP", None, reason)

    def record_with_expected(
        self,
        subtask: int,
        tool: str,
        status: str,
        data: Any,
        expected: Sequence[ExpectedOutcome],
    ) -> None:
        """Turn a declared HMC limitation into SKIP; record other outcomes verbatim.

        An ``InvalidDispatch`` failure is the harness's own defect, so it is
        recorded before any declaration is consulted — that is the substitution
        the old substring match allowed.
        """
        if (
            status == "FAIL"
            and isinstance(data, CallFailure)
            and data.exception_type != "InvalidDispatch"
        ):
            for outcome in expected:
                if outcome.matches(data):
                    self.skip(subtask, tool, outcome.reason)
                    return
        self.record(subtask, tool, status, data)

    def record_verified(
        self,
        subtask: int,
        tool: str,
        *,
        operation: str,
        scenario: str,
        assertions: Sequence[Assertion],
        cleanup: str,
        data: Any,
        surface: str = "mcp",
    ) -> None:
        """Record one scenario's asserted postconditions — the only promoting path."""
        if surface not in {"mcp", "cli"}:
            raise ValueError("verification surface must be mcp or cli")
        status, note = grade_assertions(assertions, cleanup)
        if not SCENARIO_ID.fullmatch(scenario):
            raise ValueError(f"scenario id is not a closed-shape token: {scenario!r}")
        passed = status == "PASS"
        self.record(
            subtask,
            tool,
            status,
            data,
            note,
            result="passed" if passed else "failed",
        )
        recorded = {
            "operation": operation,
            # ``tested_commit``, ``hmc_release``,
            # ``hardware_family`` and ``schema_version`` are filled at emission;
            # ``channel`` is not derivable there, so it is written here.
            "observation": {
                "id": _observation_id(
                    subtask,
                    tool.lower().replace(" ", "-") if surface == "cli" else tool,
                ),
                "channel": "live",
                "result": "passed" if passed else "failed",
                "scenario": scenario,
                "observed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cleanup": cleanup,
                "assertions": [item.id for item in assertions if item.holds],
            },
        }
        if surface == "cli":
            self.results[-1]["cli_observation"] = recorded
        else:
            self.observations.append(recorded)


# ---------------------------------------------------------------------------
# ST0 — Capture baseline LPAR state
# ---------------------------------------------------------------------------


SUBTASKS = {
    0: capture_lpar_baseline,
    1: inventory_connectivity,
    2: inventory_network,
    3: inventory_storage,
    4: inventory_lpar_profiles,
    5: inspect_metrics_templates,
    6: inventory_users,
    7: exercise_cli_escape_hatch,
    8: exercise_lpar_lifecycle,
    9: mutate_virtual_networking,
    10: mutate_lpar_properties,
    11: exercise_users,
    12: inspect_metrics_jobs,
    13: validate_provisioning_dry_run,
    14: exercise_storage_provisioning,
    15: restore_lpar_baseline,
    16: vmedia_bootstrap_and_create_repo,
    17: vmedia_short_repo_lifecycle,
    18: vmedia_upload_iso,
    19: vmedia_mount_unmount,
    20: vmedia_boot_verification,
    21: vmedia_mapping_crossvalidation,
    22: vmedia_teardown,
    23: exercise_sriov_assignment,
    24: exercise_dedicated_pcie_assignment,
    25: exercise_bare_cec,
    dedicated_pcie.INVENTORY_SUBTASK: dedicated_pcie.collect_adapter_inventory,
    37: exercise_vios_backup,
    38: exercise_pcm_preferences,
    39: exercise_lpar_config,
    40: exercise_disk_lifecycle,
    41: exercise_lpar_power,
    42: exercise_volume_group,
    43: exercise_backup_artifacts,
    44: exercise_system_profiles,
    45: exercise_profile_contract,
    46: partition_profiles.exercise_partition_profiles,
    47: exercise_lpar_settings,
    48: exercise_lpar_reporting,
    49: exercise_lpar_physical_io,
    50: exercise_memory_quantities,
    51: exercise_lpar_vtpm,
    70: exercise_lpar_reconfigure,
    52: exercise_lpar_security_policy,
    53: exercise_lpar_linux_roles,
    54: exercise_memory_move,
    66: exercise_paging_switchover,
    67: exercise_memory_statistics,
    61: exercise_processor_move,
    55: exercise_lpar_hardware_memory,
    56: exercise_processor_quantities,
    57: exercise_lpar_affinity_group,
    65: exercise_creation_memory,
    58: exercise_creation_memory_layout,
    59: exercise_processor_sharing_weight,
    64: exercise_accelerator_qos,
    71: vmedia_media_change,
    72: exercise_provision_boot,
    73: exercise_logical_workflow,
    74: exercise_lpar_vscsi_client,
    75: exercise_processor_pool,
    76: exercise_partition_processor_pool,
    77: exercise_product_netboot,
    78: exercise_vdisk_resize,
}
_SCENARIO_MODULES = frozenset(inspect.getmodule(task) for task in SUBTASKS.values())

# New registrations require an explicit decision before joining the default run.
DEFAULT_SUBTASKS = (*range(26), *range(37, 44), *range(47, 52))


SUBTASK_GROUPS: dict[str, list[int]] = {
    # ST11 creates an HMC user, so only its own arm dispatches it (#632).
    ROUND2_CORE: list(ROUND2_TASKS),
    "round2": [n for n in range(16) if n != 11],
    "sriov": [23],
    "dedicated": [24],
    # The release's ST29 reads alone (#2483): no slot is chosen or changed.
    dedicated_pcie.CORE_GROUP: list(dedicated_pcie.CORE_TASKS),
    "bare-cec": [25],
    "profiles": [0, 4, 10, 15],
    "profile-artifacts": [43],
    "system-profiles": [44],
    partition_profiles.GROUP: [46],
    partition_profiles.CORE_GROUP: [46],
    "partition-profile-contract": [45],
    "users": [11],
    # ST9 runs only in these two: its round trips need the operator's network authorization.
    network.GROUP: [2, 9],
    # The release's Ethernet check alone (#2541): one network and one client adapter.
    network.CORE_GROUP: list(network.CORE_TASKS),
    # Not in "all": the arm restores a VIOS's I/O configuration and needs its own
    # operator authorization (docs/live-testing.md).
    "vios-backup": [37],
    # Not in "all": the arm changes the managed system's PCM collection preferences,
    # which every PCM consumer of the system shares (docs/live-testing.md).
    "pcm": [38],
    # Not in "all": the arm creates, resizes, activates and deletes its own
    # partition (#1345).
    "lpar-config": [39],
    "lpar-settings": [47],
    "lpar-reporting": [48],
    "lpar-physical-io": [49],
    "lpar-vscsi-client": [74],
    "lpar-memory-quantities": [50],
    "processor-sharing-weight": [59],
    "lpar-memory-move": [54],
    "lpar-paging-switchover": [66],
    "lpar-memory-statistics": [67],
    "lpar-accelerator-qos": [64],
    "lpar-processor-move": [61],
    "lpar-processor-quantities": [56],
    "shared-processor-pool-update": [75],
    "partition-processor-pool": [76],
    "lpar-netboot": [77],
    "lpar-vtpm": [51],
    # Not in "all": the arm creates, reconfigures, activates and deletes its own
    # partition (#1226).
    "lpar-reconfigure": [70],
    "lpar-security-policy": [52],
    "lpar-hardware-memory": [55],
    "creation-memory": [65],
    "lpar-affinity-group": [57],
    "creation-memory-layout": [58],
    "lpar-linux-roles": [53],
    # ST40 mutates the VIOS's storage, so only its own arm dispatches it (#1348).
    "storage": [0, 3, 40, 42],
    # One disk cycle each (#2603): the release's own, and the one through attach-disk.
    CORE_GROUP: list(CORE_TASKS),
    ATTACH_GROUP: list(CORE_TASKS),
    # Not in "all": the arm provisions and decommissions its own partition and a
    # VIOS volume (#1346).
    "lpar-power": [41],
    # The release's ST41 alone (#2484): one directly created partition, no disk or slot.
    lpar_power.CORE_GROUP: list(lpar_power.CORE_TASKS),
    # The release's media check (#2526): one upload and one blank medium, no repository write.
    vmedia.CORE_GROUP: list(vmedia.CORE_TASKS),
    # The rest of 16-22, one need each (#2527): a VIOS without a repository, and one with.
    vmedia.REPOSITORY_GROUP: list(vmedia.REPOSITORY_TASKS),
    vmedia.BOOT_GROUP: list(vmedia.BOOT_TASKS),
    # Not in "all": powers the test partition on and off and writes raw VIOS
    # mappings to capture how a virtual optical device changes media (#1284).
    "vmedia-media-change": [16, 71, 22],
    # Not in "all": activates a partition with installer media (#1849, ADR 0326).
    "provision-boot": [72],
    # Not in "all": each boots one profile's producer launcher on the guest network and
    # records refcodes for up to 15 minutes (#1850, ADR 0328).
    "native-ubuntu-boot-started": [72],
    "native-rocky-boot-started": [72],
    # Not in "all": provisions, reconfigures, powers and decommissions its own
    # partition through the logical workflow tools (#1854).
    "logical-workflow": [73],
    # Not in "all": ST42's scratch group on one released PV, plus the If-Match probe
    # between its create and cleanup (#1850, ADR 0328).
    "vg-if-match": [0, 42],
    "vg-lifecycle": [0, 42],
    # Not in "all": grows a scratch disk and, only with LIVE_TEST_REPOSITORY_RESIZE_GIB,
    # permanently grows the media repository by one GiB (#1979, ADR 0399).
    "vdisk-resize": [0, 78],
    "all": list(range(26)),
}


_PRIVATE_RESULT_GROUPS = {
    "shared-processor-pool-update": "Processor pool update",
    "partition-processor-pool": "Partition processor pool assignment",
    "lpar-netboot": "Directed network boot",
    "lpar-paging-switchover": "Paging switch",
    "lpar-memory-statistics": "Statistics reset",
    "lpar-memory-move": "Memory move",
    "lpar-processor-move": "Processor move",
    "lpar-accelerator-qos": "Accelerator QoS",
}


def _selected_tasks(subtask: int | None, group: str | None) -> list[int]:
    if subtask is not None:
        return [subtask]
    if group is None:
        return [number for number in DEFAULT_SUBTASKS if number in SUBTASKS]
    tasks = SUBTASK_GROUPS.get(group, [])
    if not tasks:
        raise ValueError(
            f"Unknown group {group!r}. Valid groups: {', '.join(SUBTASK_GROUPS)}"
        )
    return list(tasks)


def _serves_iso(subtask: int | None, group: str | None) -> bool:
    return not {18, 20, 72}.isdisjoint(_selected_tasks(subtask, group))


def validate_iso_bind_selection(
    config: LiveTestConfig, subtask: int | None, group: str | None
) -> None:
    """Require a specific bind before dispatching a task that serves an ISO."""
    if _serves_iso(subtask, group):
        config.iso_bind_address()


def validate_network_selection(config: LiveTestConfig, group: str | None) -> None:
    """Require the approved target before the Ethernet-only group contacts the HMC."""
    if group == network.CORE_GROUP:
        network.core_target(
            config.network_target_json, config.system_name, config.lp3_name
        )


def _skips_fail(group: str | None, rows: list[dict[str, Any]]) -> bool:
    """Whether a run left out a step of a group that has no optional one."""
    return group == network.CORE_GROUP and any(row["status"] == "SKIP" for row in rows)


def _validate_private_results(
    tasks: list[int], group: str | None, results_path: str
) -> None:
    for allowed, label in _PRIVATE_RESULT_GROUPS.items():
        if not set(tasks).intersection(SUBTASK_GROUPS[allowed]):
            continue
        try:
            if group != allowed:
                raise ValueError("named opt-in group required")
            private_destination(results_path)
        except (ValueError, OSError, RuntimeError) as exc:
            raise ValueError(
                f"{label} requires new canonical absolute private results outside repositories"
            ) from exc


def _fresh_results_required(
    tasks: list[int], results_path: str, state: RunState | None
) -> bool:
    number = next((number for number in (66, 65, 58) if number in tasks), None)
    if number is None:
        return False
    stale = False
    if state is not None:
        if number == 65:
            stale = bool(
                state.artifacts.creation_memory
                or state.creation_memory_invocation is not None
            )
        elif number == 58:
            stale = bool(state.artifacts.creation_memory_layout)
    paths = [Path(results_path)]
    if number in {65, 66}:
        paths.append(evidence.observations_path(results_path))
    if stale or any(path.exists() for path in paths):
        raise ValueError(
            f"Existing ST{number} context refused; use fresh private results"
        )
    return True


def _core_selection(group: str | None, tasks: list[int], results_path: str) -> bool:
    result = Path(results_path)
    paths = (result, evidence.observations_path(results_path))
    selections = {
        **{name: (ROUTE_RESULTS[name], CORE_TASKS) for name in ROUTES},
        ROUND2_CORE: (ROUND2_RESULT, ROUND2_TASKS),
        dedicated_pcie.CORE_GROUP: (
            dedicated_pcie.CORE_RESULT,
            dedicated_pcie.CORE_TASKS,
        ),
        lpar_power.CORE_GROUP: (lpar_power.CORE_RESULT, lpar_power.CORE_TASKS),
        vmedia.CORE_GROUP: (vmedia.CORE_RESULT, vmedia.CORE_TASKS),
        network.CORE_GROUP: (network.CORE_RESULT, network.CORE_TASKS),
    }
    if dedicated_pcie.INVENTORY_SUBTASK in tasks and group != dedicated_pcie.CORE_GROUP:
        raise ValueError(
            f"ST{dedicated_pcie.INVENTORY_SUBTASK} requires "
            f"--group {dedicated_pcie.CORE_GROUP}"
        )
    for name, (filename, _) in selections.items():
        reserved = (filename, evidence.observations_path(filename).name)
        if group != name and any(path.name.casefold() in reserved for path in paths):
            raise ValueError(f"The {name} result and sidecar require --group {name}")
    if group not in selections:
        return False
    filename, expected = selections[group]
    if tuple(tasks) != expected or result.name != filename:
        raise ValueError(
            f"Use {group} with its exact selection and default result name"
        )
    from . import st42_output

    if any(
        os.path.lexists(path)
        or st42_output._receipt(path)
        or not evidence.destination_is_ignored(path)
        for path in paths
    ):
        raise ValueError(
            f"Preserve prior {group} outputs and use fresh private results"
        )
    return True


def _prepare_selection(
    subtask: int | None,
    group: str | None,
    results_path: str,
    *,
    state: RunState | None = None,
) -> tuple[list[int], list[str]]:
    """One selection gate for CLI startup and direct programmatic dispatch."""
    from . import st42_history, st42_lifecycle

    evidence.validate_netboot_destination(subtask, group, results_path)
    st42_lifecycle.validate_destination(results_path)
    for output in (Path(results_path), evidence.observations_path(results_path)):
        st42_history.protect_existing_output(output)
    conventional = st42_history.conventional(Path(results_path))
    if conventional and conventional != group:
        raise ValueError("ST42 results cannot use a different arm's conventional name")
    tasks = _selected_tasks(subtask, group)
    if _core_selection(group, tasks, results_path):
        return tasks, []
    if profile_evidence.selection(group, subtask, Path(results_path), tasks):
        return tasks, []
    if group == "vg-lifecycle":
        if subtask is not None:
            raise ValueError(
                "vg-lifecycle requires exact ST0 and ST42 selection with no subtask override"
            )
        private_destination(results_path)
        st42_history.protect_history()
        return [0, 42], []
    _validate_private_results(tasks, group, results_path)
    if _fresh_results_required(tasks, results_path, state):
        return tasks, []
    prior_paths = [results_path]
    if subtask is not None or group is not None:
        prior_paths.extend(["test-results-vmedia.json", "test-results-round2.json"])
    return tasks, prior_paths


@dataclass(frozen=True)
class RunnerArguments:
    """Validated live-run selection and result destination."""

    subtask: int | None
    group: str | None
    results_path: str
    detach_probe: bool = False


def _parse_results_arguments(
    parser: argparse.ArgumentParser, argv: list[str] | None
) -> argparse.Namespace:
    parsed = parser.parse_args(argv)
    # Older argparse strips the literal "--" even from an attached option value.
    if parsed.results_file == []:
        parsed.results_file = "--"
    return parsed


def _parse_arguments(argv: list[str] | None = None) -> RunnerArguments:
    """Parse the live-run selection without performing configuration or HMC work."""
    # RawDescriptionHelpFormatter: the default re-wraps the docstring into one
    # paragraph, collapsing the usage line and the `--no-sync` requirement into
    # prose an operator skims past.
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "subtask",
        nargs="?",
        type=int,
        choices=sorted(SUBTASKS),
        help="run one numbered subtask",
    )
    selection.add_argument(
        "--group",
        choices=tuple(SUBTASK_GROUPS),
        help="run one named subtask group",
    )
    parser.add_argument(
        "--results-file",
        help="write results to this path instead of the selection-specific default",
    )
    parser.add_argument(
        "--detach-probe",
        action="store_true",
        help="run only the bounded ST41 mapping/RMC investigation",
    )
    parsed = _parse_results_arguments(parser, argv)
    if parsed.detach_probe and parsed.group != "lpar-power":
        parser.error("--detach-probe requires --group lpar-power")
    results_path = parsed.results_file
    if results_path is None:
        results_path = (
            f"test-results-{parsed.group}.json"
            if parsed.group is not None
            else "test-results-round2.json"
        )
    return RunnerArguments(
        parsed.subtask, parsed.group, results_path, parsed.detach_probe
    )


def _run_private_group(
    group: str, description: str | None, argv: list[str] | None = None
) -> int:
    """Run a fixed opt-in group with private result custody and a restored umask."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--results-file", required=True)
    args = _parse_results_arguments(parser, argv)
    try:
        private_destination(args.results_file)
    except (ValueError, OSError, RuntimeError):
        parser.error(
            "Use new canonical absolute results in a private mode0700 directory outside repositories"
        )
    previous = os.umask(0o077)
    try:
        return _run_from_arguments(
            ["--group", group, "--results-file", args.results_file]
        )
    finally:
        os.umask(previous)


def _run_from_arguments(
    argv: list[str] | None = None, *, dlpar_sha256: str | None = None
) -> int:
    """Validate arguments, then bootstrap configuration and execute the live run."""
    arguments = _parse_arguments(argv)
    try:
        _prepare_selection(arguments.subtask, arguments.group, arguments.results_path)
    except (ValueError, OSError, RuntimeError) as exc:
        print(str(exc))
        return 1
    with _run_environment(publish=True) as added:
        if added is None:
            return 1
        with live_config.startup_inputs():
            try:
                config = LiveTestConfig.from_env_file()
                validate_iso_bind_selection(config, arguments.subtask, arguments.group)
                validate_network_selection(config, arguments.group)
                # Validated here, beside the rest of the configuration: `evidence.emit_observations`
                # runs after a completed hardware run, and an uncaught ValueError there
                # would replace the run summary and failed-test listing with a traceback.
                environment = evidence.read_environment()
            except ValueError as exc:
                print(f"❌ {exc}")
                return 1
            # Both destinations are checked before the run, not after it. The results
            # document holds every tool response verbatim on the success path — the raw
            # HMC data `.gitignore` line 1 describes as internal hostnames, addresses and
            # serials — so a `--results-file` stem no pattern covers must cost a startup
            # exit, never a completed run against real hardware whose output then has
            # nowhere safe to land.
            unsafe = [
                str(path)
                for path in (
                    Path(arguments.results_path),
                    evidence.observations_path(arguments.results_path),
                )
                if not evidence.destination_is_ignored(path)
            ]
            if unsafe:
                print(
                    "❌ git does not ignore "
                    + ", ".join(unsafe)
                    + " — choose a results "
                    "path matching an ignored pattern (see .gitignore)"
                )
                return 1
            hmc_config = _bootstrap_config(added)
            if hmc_config is None:
                return 1
        return asyncio.run(
            _execute_run(
                subtask_filter=arguments.subtask,
                results_path=arguments.results_path,
                group=arguments.group,
                detach_probe=arguments.detach_probe,
                dlpar_sha256=dlpar_sha256,
                hmc_config=hmc_config,
                config=config,
                environment=environment,
            )
        )


def _restore_artifacts_from_results(
    state: RunState,
    hmc_config: HMCConfig,
    results_path: str = "test-results-round2.json",
) -> bool:
    """Pre-seed artifacts from a compatible previous live-test report."""
    path = Path(results_path)
    try:
        if not path.exists():
            return False
        from . import st42_history

        saved = st42_history.read_result(path)
        if not isinstance(saved, dict):
            raise TypeError("results document must be a JSON object")
        saved_run, saved_artifacts = saved.get("run", {}), saved.get("artifacts")
        if not isinstance(saved_run, dict) or not isinstance(saved_artifacts, dict):
            raise TypeError("results run/artifacts must be JSON objects")
        saved_tasks = saved_run.get("subtasks", [])
        if not isinstance(saved_tasks, list):
            raise TypeError("results subtasks must be an array")
        if (
            state.group == "creation-memory"
            or saved_run.get("group") == "creation-memory"
            or 65 in saved_tasks
            or saved_artifacts.get("creation_memory")
        ):
            raise ValueError("creation-memory context cannot be restored")
        if (
            state.group == "creation-memory-layout"
            or saved_run.get("group") == "creation-memory-layout"
            or 58 in saved_tasks
            or saved_artifacts.get("creation_memory_layout")
        ):
            raise ValueError("creation-memory-layout context cannot be restored")
        # `run` is provenance about the writing run, not state to restore, so it
        # is tolerated rather than required: a document written before the block
        # existed still resumes.
        if set(saved) - {"run"} != {"config", "hmc", "artifacts", "results"}:
            raise ValueError("results document has an unsupported shape")
        if decode_saved_config(saved["config"]) != state.config:
            raise ValueError("results configuration does not match this run")
        saved_hmc = saved["hmc"]
        current_hmc = hmc_identity(hmc_config)
        if not isinstance(saved_hmc, dict) or set(saved_hmc) != set(current_hmc):
            raise TypeError("results hmc identity must contain the expected fields")
        if any(
            type(saved_hmc[key]) is not type(value)
            for key, value in current_hmc.items()
        ):
            raise TypeError("results hmc identity has the wrong JSON type")
        if saved_hmc != current_hmc:
            raise ValueError("results HMC identity does not match this run")
        if "vmedia_repo_pending" not in saved_artifacts:
            saved_artifacts |= vmedia.restored_claim(saved_artifacts, saved["results"])
        candidate = decode_artifacts(saved_artifacts)
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
        KeyError,
    ) as exc:
        print(f"  ⚠️  Could not restore artifacts from {results_path}: {exc}")
        return False

    # Recovery witnesses belong to one invocation, never to restored context.
    candidate.lp3_baseline.pop("round2_snapshot", None)
    candidate.lp3_baseline.pop("round2_fixture", None)
    state.artifacts = candidate
    print(
        f"  ℹ  Artifacts restored from {results_path} "
        f"(vios_uuid={candidate.vios_uuid}, "
        f"system_uuid={candidate.system_uuid}, "
        f"vg_uuid={candidate.vg_uuid})"
    )
    return True


@asynccontextmanager
async def served_client() -> AsyncGenerator[Client]:
    """A client connected to the application exactly as a live run composes it.

    The one owner of that composition: every live-test entry point that reads the
    served schemas goes through here, rather than composing its own application.
    """
    # The escape hatch is opted in because this harness drives `hmc_run_command`
    # against a real HMC. `permits` and `authorize` come from the policy just composed:
    # calling the toggle with neither would register the tool whatever the policy says
    # and leave its handler unwrapped, so the live run would stop being evidence about
    # the path an operator actually takes.
    policy = compile_legacy_policy(
        TOOL_SECURITY, (DEFAULT_CONNECTION_TOKEN,), include_arbitrary_command=True
    )
    # The registered listing (ADR 0330): the runner reads every specialist's served
    # schema, and a listed tool's structured result reaches it typed.
    mcp = create_mcp(policy, catalog="registered")
    permits, authorize = _gates(policy)
    await configure_arbitrary_command_tool(
        True, mcp, permits=permits, authorize=authorize
    )
    async with Client(mcp) as client:
        yield client


async def served_schemas(client: Client) -> dict[str, dict[str, Any]]:
    """The input schema *client* is served for each tool, by tool name."""
    return {tool.name: tool.input_schema for tool in await client.list_tools()}


async def main(
    subtask_filter: int | None = None,
    results_path: str = "test-results-round2.json",
    group: str | None = None,
    config: LiveTestConfig | None = None,
    hmc_config: HMCConfig | None = None,
    environment: tuple[str, str] | None = None,
    detach_probe: bool = False,
) -> int:
    if detach_probe and (group != "lpar-power" or subtask_filter is not None):
        print("--detach-probe requires --group lpar-power without a subtask")
        return 1
    try:
        publishes = hmc_config is None or _serves_iso(subtask_filter, group)
    except ValueError as exc:
        print(f"❌ {redact_failure_text(str(exc))}")
        return 1
    with _run_environment(publish=publishes) as added:
        if added is None:
            return 1
        with live_config.startup_inputs():
            try:
                if config is None:
                    config = LiveTestConfig.from_env_file()
                    if environment is None:
                        environment = evidence.read_environment()
                if hmc_config is None:
                    hmc_config = _bootstrap_config(added)
                    if hmc_config is None:
                        return 1
                else:
                    hmc_config.validate_credentials()
            except ValueError as exc:
                print(f"❌ {redact_failure_text(str(exc))}")
                return 1
        return await _execute_run(
            subtask_filter=subtask_filter,
            results_path=results_path,
            group=group,
            config=config,
            hmc_config=hmc_config,
            environment=environment,
            detach_probe=detach_probe,
        )


def validate_profile_settings(group, environment):
    if group not in profile_evidence.GROUPS:
        return
    schema = env_var_value("HMC_SCHEMA_VERSION")
    omitted = group == partition_profiles.GROUP and not schema
    valid = schema != "(not set)" and capability_schema.matches(
        capability_schema.SCHEMA_VERSION, schema
    )
    if environment is None or not (omitted or valid):
        raise ValueError(
            "ST46 observations need LIVE_TEST_ENV_HMC_RELEASE and LIVE_TEST_ENV_HARDWARE_FAMILY "
            "and a valid HMC_SCHEMA_VERSION (optional for standalone only)"
        )


async def _execute_run(
    *,
    subtask_filter: int | None,
    results_path: str,
    group: str | None,
    config: LiveTestConfig,
    hmc_config: HMCConfig,
    environment: tuple[str, str] | None,
    detach_probe: bool,
    dlpar_sha256: str | None = None,
) -> int:
    try:
        validate_iso_bind_selection(config, subtask_filter, group)
        validate_network_selection(config, group)
        scenario_validation.validate_declared_outcomes(_SCENARIO_MODULES)
        validate_profile_settings(group, environment)
        repo_root = evidence.repository_root()
    except (OSError, ValueError) as exc:
        print(f"❌ {redact_failure_text(str(exc))}")
        return 1
    state = RunState(config=config, group=group)
    state.hmc_config = hmc_config
    print(f"Starting live integration tests at {datetime.now(UTC).isoformat()}")
    schema_version = env_var_value("HMC_SCHEMA_VERSION") or "(not set)"
    print(f"HMC_SCHEMA_VERSION={schema_version}")
    if environment is not None and not capability_schema.SCHEMA_VERSION.fullmatch(
        schema_version
    ):
        # A warning, not an exit: a run starts whatever the variable holds (#875),
        # and preflight predicts exactly that. Said here so the operator can stop
        # before the hardware run rather than learn it from the emission step.
        print(
            "⚠️  HMC_SCHEMA_VERSION is not V<n>_<n>[_<n>...] or unset — this run's "
            "observations will not be written"
        )

    try:
        tasks, prior_paths = _prepare_selection(
            subtask_filter, group, results_path, state=state
        )
    except (ValueError, OSError, RuntimeError) as exc:
        print(str(exc))
        return 1

    if group == "vg-lifecycle":
        from . import st42_connection, st42_lifecycle, st42_reservation

        try:
            disabled = st42_reservation.release_absent(state.config)
            if not disabled:
                st42_reservation.release_pair(state.config)
                st42_connection.source(hmc_config)
            state.st42_output_owner = st42_lifecycle.claim_outputs(
                results_path, disabled=disabled
            )
        except (OSError, ValueError, TypeError) as exc:
            print(f"Could not reserve ST42 outputs: {exc}")
            return 1
        state.st42_result = results_path
    if group == "lpar-netboot":
        try:
            if Path(results_path).parent != Path(state.config.netboot_fixture).parent:
                raise ValueError(
                    "ST77 requires the results and fixture in the same private directory"
                )
            private_files.write(results_path, {}, fresh=True)
        except (ValueError, OSError):
            print(
                "ST77 could not reserve its results file; use a fresh private destination."
            )
            return 1
        # The newly reserved file has no artifacts to restore.
        prior_paths = [prior for prior in prior_paths if prior != results_path]

    if dlpar_sha256 is not None:
        from .arms import running_guest

        try:
            if group != "lpar-config" or subtask_filter is not None:
                raise ValueError("select only lpar-config for the guest attempt")
            state.dlpar_attempt = running_guest.begin(
                config, hmc_config, dlpar_sha256, Path(results_path)
            )
        except running_guest.ERRORS as error:
            print(f"ST39 refused the guest attempt ({type(error).__name__})")
            return 1
        prior_paths = []

    for prior in prior_paths:
        if Path(prior).exists():
            restored = _restore_artifacts_from_results(state, hmc_config, prior)
            if prior == results_path and not restored:
                print(
                    "❌ Existing results cannot be restored; use another --results-file."
                )
                return 1
            if prior != results_path:
                # Another run's file keeps its own record of the running partition, the boot
                # order and its claim: a copy would outlive the repository, so it is at most
                # pending.
                copied = state.artifacts
                copied.vmedia_powered_on = False
                copied.vmedia_repo_pending = vmedia.doubtful_group(copied)
                copied.vmedia_repo_created = False
                if copied.vmedia_orig_boot_order:
                    copied.vmedia_orig_boot_order = []
                    print(
                        f"  ⚠️  {prior} holds a saved boot order that its run did not "
                        "restore. This run does not write it. Compare it with the pending "
                        "boot order of the test partition, and only when it is still wanted "
                        "restore it from that file: live_test_runner.py 22 --results-file "
                        f"{prior}"
                    )
            break

    full_storage = group == "storage" and subtask_filter is None

    def write_results(partial: bool) -> None:
        evidence.write_results(
            Path(results_path),
            json.dumps(
                {
                    "run": evidence.run_provenance(
                        tasks,
                        group,
                        repo_root,
                        schema_version,
                        partial,
                        detach_probe=detach_probe,
                    ),
                    **(
                        {"dlpar_attempt": state.dlpar_attempt}
                        if state.dlpar_attempt
                        else {}
                    ),
                    "config": asdict(state.config),
                    "hmc": hmc_identity(hmc_config),
                    "artifacts": asdict(state.artifacts),
                    "results": state.results,
                },
                indent=2,
                default=str,
            ),
            durable=group in {"lpar-netboot", "vg-lifecycle", *profile_evidence.GROUPS}
            or state.dlpar_attempt is not None,
            **(
                {"st42_owner": state.st42_output_owner}
                if state.st42_output_owner
                else {}
            ),
        )

    state.checkpoint = lambda: write_results(partial=True)
    stopped_early = False

    try:
        observer = (
            running_guest.observe(
                state.dlpar_attempt["fixture"],
                hmc_config,
                state.dlpar_documents,
                state=state,
            )
            if state.dlpar_attempt
            else nullcontext()
        )
        with observer:
            async with served_client() as client:
                state.schemas = await served_schemas(client)
                for n in tasks:
                    if (
                        n == 42
                        and full_storage
                        and not disk_lifecycle_complete(
                            state.results, state.artifacts.storage_disk_name
                        )
                    ):
                        state.skip(n, "scratch volume group", DISK_INCOMPLETE)
                        continue
                    fn = SUBTASKS.get(n)
                    if fn:
                        if detach_probe and n == 41:
                            await exercise_detach_probe(client, state)
                        else:
                            await fn(client, state)
                    else:
                        state.record(n, "runner", "FAIL", f"Unknown sub-task {n}")
                    if group == ROUND2_CORE and any(
                        row["status"] != "PASS" for row in state.results
                    ):
                        stopped_early = n != tasks[-1]
                        break
    except vmedia.RecordedTargetConflict as conflict:
        # Nothing was changed, so the earlier file must stay as it is.
        print(f"❌ {conflict}")
        return 1
    except BaseException as error:
        # An interrupted run is the one whose operator needs the ST0 baseline and
        # the run marker to restore by hand, so persist what was gathered before
        # re-raising. A failed write must not replace the run's own failure.
        try:
            write_results(partial=True)
            print(f"Partial results written to {results_path}")
        except (OSError, TypeError, ValueError) as exc:
            print(
                f"⚠️  Could not write partial results: {redact_failure_text(str(exc))}"
            )
        if group in profile_evidence.GROUPS and isinstance(error, Exception):
            print(f"ST46 failed ({type(error).__name__}); reconcile manually")
            return 1
        raise
    finally:
        state.iso_http_server.close()

    if group not in profile_evidence.GROUPS:
        write_results(partial=stopped_early)

    emitted = False
    if repo_root is None:
        print("not inside the hmcpctl repository — observations not written")
    else:
        emitted = evidence.emit_observations(
            state,
            evidence.observations_path(results_path),
            environment,
            schema_version,
            repo_root,
        )

    if group in profile_evidence.GROUPS:
        try:
            if not emitted:
                write_results(partial=True)
                return 1
            if group == partition_profiles.CORE_GROUP:
                sidecar = evidence.observations_path(results_path)
                state.artifacts.partition_profile_lifecycle["observations_sha256"] = (
                    profile_evidence.file_digest(sidecar)
                )
            profile_evidence.finish_report(Path(results_path), write_results)
        except (KeyError, IndexError, TypeError, AttributeError, OSError, ValueError):
            print("ST46 incomplete; preserve private outputs and reconcile manually")
            return 1

    total = len(state.results)
    passed = sum(1 for r in state.results if r["status"] == "PASS")
    failed = sum(1 for r in state.results if r["status"] == "FAIL")
    skipped = sum(1 for r in state.results if r["status"] == "SKIP")
    print(f"\n{'=' * 60}")
    print(f"TOTAL: {total}  ✅ PASS: {passed}  ❌ FAIL: {failed}  ⚠️  SKIP: {skipped}")
    print(f"Results written to {results_path}")

    if failed:
        print("\nFailed tests:")
        for r in state.results:
            if r["status"] == "FAIL":
                print(f"  ST{r['subtask']} {r['tool']}")
                print(f"    {str(redact_failure_data(r['data']))[:200]}")
    if group in ROUTES and not route_complete(
        group, state.results, state.artifacts.storage_disk_name
    ):
        print(DISK_INCOMPLETE)
        return 1
    if vmedia.incomplete(group, state.results) or _skips_fail(group, state.results):
        return 1
    return 1 if failed or stopped_early else 0
