import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
QUALITY_TOOLS = {
    "detect-secrets",
    "prek",
    "ruff",
    "ty",
    "zizmor",
}
TY_INCLUDE = ["src/hmcpctl", "scripts"]
RUFF_EXTEND_SELECT = {
    "E401",
    "E402",
    "E701",
    "E702",
    "E703",
    "E711",
    "E712",
    "E713",
    "E714",
    "E721",
    "E731",
    "E741",
    "E742",
    "E743",
    "F403",
    "F405",
    "F406",
    "F722",
    "DTZ001",
    "DTZ005",
    "DTZ006",
    "DTZ007",
    "DTZ011",
    "DTZ012",
    "DTZ901",
}
RUFF_PER_FILE_IGNORE_MODULES = {
    "tests/unit/test_audit.py",
    "tests/unit/test_ownership.py",
}
BASELINED_FINDINGS = {
    # Reviewed public Git/source hashes and derived observation IDs (#2266).
    "docs/capabilities/hardware-history-gaps.json": 16,
    "docs/capabilities/hardware-history-sources.json": 35,
    "docs/capabilities/hardware-history.json": 149,
    "scripts/hardware_history.py": 6,
    "tests/scripts/test_hardware_history.py": 4,
    "justfile": 1,
    # Public PDF checksum and extracted code-inventory checksum (#1690).
    "src/hmcpctl/_progress_codes.json": 2,
    "tests/app/test_cli.py": 2,
    "tests/conftest.py": 1,
    # SHA-256 digests of the 171 indexed schema sources (#1813).
    "tests/fixtures/live/vocabulary/enums-v9r2-sp953.json": 171,
    # An enum type name long enough to read as Base64 entropy, once per enum list (#1202).
    "tests/fixtures/live/vocabulary/enums-v10r3-p10-9080-hex.json": 1,
    "tests/fixtures/live/vocabulary/enums-v10r3-p8-8247-22l.json": 1,
    "tests/fixtures/live/vocabulary/enums-v10r3-p9.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p10-9028-21b.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p10-9043-mrx.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p10-9080-hex.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p10-9105-22b.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p10-9105-42a.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p11-9043-mru.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p11-9242-21b.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p11-9824-42a.json": 1,
    "tests/fixtures/live/vocabulary/enums-v11r2-p9-9009-42a.json": 1,
    "tests/fixtures/progress-code-inventory.json": 1,
    "tests/unit/test_ssh.py": 1,
}
# ADR 0381: promotion evidence digests, skipped only as whole lines of exactly this shape.
EVIDENCE_HEX_LINES = [
    r'^\s*"tested_commit": "[0-9a-f]{40}",?$',
    r'^\s*"closure_fingerprint": "[0-9a-f]{64}",?$',
]
SECRET_FILTERS = [
    {"path": "detect_secrets.filters.allowlist.is_line_allowlisted"},
    {
        "path": "detect_secrets.filters.common.is_baseline_file",
        "filename": ".secrets.baseline",
    },
    *(
        {"path": f"detect_secrets.filters.heuristic.{name}"}
        for name in (
            "is_indirect_reference",
            "is_likely_id_string",
            "is_lock_file",
            "is_not_alphanumeric_string",
            "is_potential_uuid",
            "is_prefixed_with_dollar_sign",
            "is_sequential_string",
            "is_swagger_file",
            "is_templated_secret",
        )
    ),
    {
        "path": "detect_secrets.filters.regex.should_exclude_line",
        "pattern": EVIDENCE_HEX_LINES,
    },
]
CI_ACTIONS = {
    "actions/checkout",
    "actions/download-artifact",
    "actions/upload-artifact",
    "astral-sh/setup-uv",
    "docker/setup-qemu-action",
    "extractions/setup-just",
}
# The gates this repository must not lose. Not derived on purpose: `static` and
# .pre-commit-config.yaml agreeing with each other is silent when a gate is deleted
# from both, and which gates must exist is a judgement no file states (ADR 0098 §1b).
STATIC_GATES = {
    "lint",
    "format-check",
    "typecheck",
    "secrets",
    "workflow-security",
    "env-vars",
    "nicknames",
    "test-layout",
    "capability-inventory",
    "tool-docs-check",
    "adr-numbering",
    "doc-freshness",
    "doc-links",
    "live-vocabulary",
    "scenario-gap",
}
SUPPORTED_PYTHONS = ["3.11", "3.12", "3.13", "3.14", "3.15"]
NATIVE_MATRIX = [("amd64", "ubuntu-24.04", version) for version in SUPPORTED_PYTHONS]
QEMU_IMAGE = (
    "docker.io/tonistiigi/binfmt@"
    "sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0"
)
PPC64LE_BASE = (
    "ubuntu:24.04@"
    "sha256:561618e2c15bf2397621dd04f96926663a3b5616c189cf7e38db7e82f5c538ea"
)
UV_PPC64LE_SHA256 = (
    "4b7857be36535a31dc1e670b79d6"  # pragma: allowlist secret
    "63bc278f1177e53d3e499e1ed300b72cbd14"  # pragma: allowlist secret
)


def _copy_tracked_project(destination: Path) -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\0")
    for relative in filter(None, tracked):
        source = ROOT / relative
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _job_body(workflow: str, name: str) -> str:
    """Slice one job at its structural boundary — the next top-level job header.

    Anchoring on a named neighbour instead lets the body swallow every job
    between the two, so an assertion meant for one job passes while sitting in
    another, and inserting a job silently widens the window.
    """
    match = re.search(
        rf"^  {re.escape(name)}:\n(?P<body>.*?)(?=^  \S+:$|\Z)",
        workflow,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"job not found in workflow: {name}"
    return match["body"]


def _inactive_ppc64le_job(workflow: str) -> tuple[str, str]:
    template = re.search(
        r"^  # ppc64le-release-artifact-template: begin\n"
        r"(?P<body>(?:^  #.*\n)+)"
        r"^  # ppc64le-release-artifact-template: end\n",
        workflow,
        re.MULTILINE,
    )
    assert template
    body = "".join(
        f"{line.removeprefix('  # ')}\n" for line in template["body"].splitlines()
    )
    active_workflow = workflow[: template.start()] + workflow[template.end() :]
    return active_workflow, body


SCORECARD_ACTIONS = {
    "actions/checkout",
    "actions/upload-artifact",
    "github/codeql-action/upload-sarif",
    "ossf/scorecard-action",
}


def _assert_quality_tool_pins(requirements: list[str]) -> None:
    by_name: dict[str, list[str]] = {}
    for requirement in requirements:
        name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
        if name:
            canonical = re.sub(r"[-_.]+", "-", name[0]).lower()
            by_name.setdefault(canonical, []).append(requirement)
    for tool in QUALITY_TOOLS:
        pins = by_name.get(tool, [])
        assert len(pins) == 1, (tool, pins)
        assert re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9.!+_-]*",
            pins[0],
        ), pins[0]


def _assert_action_pins(workflow: str, expected_actions: set[str]) -> None:
    lines = re.findall(r"uses:[ \t]*(.*)$", workflow, re.MULTILINE)
    names = set()
    for line in lines:
        pin = re.fullmatch(
            r"(?P<name>[^\s@]+)@[0-9a-f]{40}  # v[0-9]+(?:\.[0-9]+\.[0-9]+)?",
            line,
        )
        assert pin, line
        names.add(pin["name"])
    assert names == expected_actions


def test_quality_tools_are_pinned_with_a_strict_type_boundary() -> None:
    with (ROOT / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)

    _assert_quality_tool_pins(project["dependency-groups"]["dev"])
    assert project["tool"]["ty"]["src"]["include"] == TY_INCLUDE
    assert "rules" not in project["tool"]["ty"]
    ruff = project["tool"]["ruff"]
    assert "exclude" not in ruff
    assert "ignore" not in ruff["lint"]
    assert set(ruff["lint"]["extend-select"]) == RUFF_EXTEND_SELECT
    assert set(ruff["lint"]["per-file-ignores"]) == RUFF_PER_FILE_IGNORE_MODULES


def test_quality_tool_pin_versions_can_change() -> None:
    _assert_quality_tool_pins([f"{tool}==999.0.0" for tool in QUALITY_TOOLS])


@pytest.mark.parametrize(
    "replacement",
    [None, "ruff", "ruff>=1.0", "ruff==1.*", "ruff==", "ruff[extra]==1.0"],
)
def test_quality_tool_pins_reject_missing_or_malformed_requirements(
    replacement,
) -> None:
    requirements = [f"{tool}==999.0.0" for tool in QUALITY_TOOLS - {"ruff"}]
    if replacement is not None:
        requirements.append(replacement)
    with pytest.raises(AssertionError):
        _assert_quality_tool_pins(requirements)


@pytest.mark.parametrize("duplicate", ["ruff==1.0", "ruff>=1.0", "Ruff==1.0"])
def test_quality_tool_pins_reject_duplicate_names(duplicate: str) -> None:
    requirements = [f"{tool}==999.0.0" for tool in QUALITY_TOOLS]
    with pytest.raises(AssertionError):
        _assert_quality_tool_pins([*requirements, duplicate])


@pytest.mark.parametrize("expected_actions", [CI_ACTIONS, SCORECARD_ACTIONS])
@pytest.mark.parametrize("version", ["v999", "v999.1.2"])
def test_action_pin_versions_and_shas_can_change(
    expected_actions, version: str
) -> None:
    workflow = "\n".join(
        f"        uses: {action}@{'a' * 40}  # {version}" for action in expected_actions
    )
    _assert_action_pins(workflow, expected_actions)


@pytest.mark.parametrize(
    "suffix",
    [
        "@v1  # v1",
        "@abc123  # v1",
        f"@{'g' * 40}  # v1",
        f"@{'a' * 40}",
        f"@{'a' * 40}  # 1.2.3",
        f"@{'a' * 40}  # v1.2",
        f"@{'a' * 40}  # v1.2.3 trailing",
    ],
)
@pytest.mark.parametrize(
    "prefix", ["        uses: ", "      - uses: ", "  #       uses: "]
)
def test_action_pins_reject_malformed_occurrences(suffix: str, prefix: str) -> None:
    with pytest.raises(AssertionError):
        _assert_action_pins(f"{prefix}required/action{suffix}", {"required/action"})


@pytest.mark.parametrize("actions", [set(), {"required/action", "extra/action"}])
def test_action_pins_reject_changed_name_sets(actions: set[str]) -> None:
    workflow = "\n".join(f"uses: {action}@{'a' * 40}  # v1" for action in actions)
    with pytest.raises(AssertionError):
        _assert_action_pins(workflow, {"required/action"})


def test_action_pins_check_each_repeated_occurrence() -> None:
    valid = f"uses: required/action@{'a' * 40}  # v1"
    _assert_action_pins(f"{valid}\n{valid}", {"required/action"})
    with pytest.raises(AssertionError):
        _assert_action_pins(f"{valid}\nuses: required/action@v1", {"required/action"})


@pytest.mark.parametrize("action", ["required/action", "extra/action"])
@pytest.mark.parametrize("multiline", [False, True])
def test_action_pins_reject_inline_mapping_occurrences(
    action: str, multiline: bool
) -> None:
    valid = f"uses: required/action@{'a' * 40}  # v1"
    if multiline:
        inline = f"  - {{uses:\n      {action}@{'a' * 40}  # v1\n    }}"
    else:
        inline = f"  - {{uses: {action}@{'a' * 40}}}  # v1"
    with pytest.raises(AssertionError):
        _assert_action_pins(f"{valid}\n{inline}", {"required/action"})


@pytest.fixture(scope="module")
def just_recipes():
    result = subprocess.run(
        [
            "just",
            "--justfile",
            str(ROOT / "justfile"),
            "--dump",
            "--dump-format",
            "json",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return json.loads(result.stdout)["recipes"]


def _recipe_commands(recipes, recipe: str, *arguments: str) -> list[list[str]]:
    # Just's dry run omits the '-' modifier that swallows command failures.
    literal_body = "\n".join(
        "".join(part for part in line if isinstance(part, str))
        for line in recipes[recipe]["body"]
    ).replace("\\\n", "")
    for line in literal_body.splitlines():
        assert not line.lstrip().lstrip("@").startswith("-"), (
            f"{recipe}: verification commands must propagate failure"
        )
    result = subprocess.run(
        [
            "just",
            "--justfile",
            str(ROOT / "justfile"),
            "--color",
            "never",
            "--dry-run",
            "--no-deps",
            recipe,
            *arguments,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return [
        shlex.split(line)
        for line in result.stderr.replace("\\\n", "").splitlines()
        if line.strip()
    ]


def test_justfile_exposes_one_composed_verification_graph(just_recipes) -> None:
    assert {
        "setup",
        "lint",
        "typecheck",
        "secrets",
        "workflow-security",
        "env-vars",
        "nicknames",
        "tool-docs",
        "tool-docs-check",
        "adr-numbering",
        "doc-freshness",
        "static",
        "test",
        "test-verbose",
        "smoke",
        "smoke-verbose",
        "verify",
        "verify-runtime",
        "verify-runtime-checks",
        "verify-collected",
    } <= just_recipes.keys()
    # Real route probes check the dependency graph and failure propagation. Their
    # replaced leaf bodies still need these executable/script/argument contracts.
    python_recipes = {
        "adr-numbering": ["scripts/check_adr_numbering.py"],
        "doc-freshness": ["scripts/check_generated_docs.py"],
        "doc-links": ["scripts/check_doc_links.py"],
        "tool-docs": ["scripts/gen_tool_reference.py"],
        "tool-docs-check": ["scripts/gen_tool_reference.py", "--check"],
        "verify-artifacts": ["tests/validate_release_artifacts.py", "dist", "."],
        "test": ["scripts/run_tests.py"],
        "smoke": ["scripts/smoke_mcp.py"],
        "smoke-verbose": ["scripts/smoke_mcp.py", "--verbose"],
    }
    for recipe, arguments in python_recipes.items():
        assert _recipe_commands(just_recipes, recipe) == [
            ["uv", "run", "--no-sync", "python", *arguments]
        ], recipe
    (pytest_command,) = _recipe_commands(just_recipes, "test-verbose")
    assert pytest_command[:4] == ["uv", "run", "--no-sync", "pytest"]
    assert set(pytest_command[4:]) == {"-q", "--cov-report=term-missing"}
    (build,) = _recipe_commands(just_recipes, "build")
    assert build[:2] == ["uv", "build"]
    assert sorted(build[2:]) == sorted(
        ["--clear", "--wheel", "--sdist", "--out-dir", "dist", "."]
    )
    assert build[build.index("--out-dir") + 1] == "dist"
    (secrets,) = _recipe_commands(just_recipes, "secrets")
    assert secrets[:14] == [
        "git",
        "ls-files",
        "-z",
        "|",
        "xargs",
        "-0",
        "-P",
        "4",
        "-n",
        "100",
        "uv",
        "run",
        "--no-sync",
        "detect-secrets-hook",
    ]
    assert secrets[-1] == "--"
    assert sorted(secrets[14:-1]) == sorted(
        ["--baseline", ".secrets.baseline", "--no-verify"]
    )
    assert secrets[secrets.index("--baseline") + 1] == ".secrets.baseline"
    justfile = (ROOT / "justfile").read_text()
    assert re.search(r"hmcpctl [a-z][a-z-]* --help", justfile) is None, (
        "name a group's help here and it is a hand-maintained list again; "
        "scripts/smoke_cli_groups.py derives them from the Typer app"
    )


@pytest.mark.parametrize("arguments", [(), ("__first_arg__", "__second_arg__")])
def test_verification_report_forwards_arguments(just_recipes, arguments) -> None:
    assert _recipe_commands(just_recipes, "verification-report", *arguments) == [
        [
            "uv",
            "run",
            "--no-sync",
            "python",
            "scripts/check_capability_inventory.py",
            "--verification-report",
            *arguments,
        ]
    ]


def test_collected_verification_forwards_selected_python(just_recipes) -> None:
    recipe = just_recipes["verify-collected"]
    (parameter,) = recipe["parameters"]
    (collection,) = [
        dependency
        for dependency in recipe["dependencies"]
        if dependency["recipe"] == "test-collected"
    ]
    assert collection["arguments"] == [["variable", parameter["name"]]]


def test_just_recipes_sync_only_in_setup_and_otherwise_run_without_sync(
    just_recipes,
) -> None:
    sync_recipes, run_arguments = [], []
    for name, recipe in just_recipes.items():
        literal_body = "\n".join(
            "".join(part for part in line if isinstance(part, str))
            for line in recipe["body"]
        ).replace("\\\n", "")
        for line in literal_body.splitlines():
            words = shlex.split(line.lstrip().lstrip("@-"), comments=True)
            for index in range(len(words) - 1):
                if words[index : index + 2] == ["uv", "sync"]:
                    sync_recipes.append(name)
                if words[index : index + 2] == ["uv", "run"]:
                    run_arguments.append(words[index + 2 :])
    assert sync_recipes == ["setup"]
    sync, hooks, *_ = _recipe_commands(just_recipes, "setup")
    assert sync[:2] == ["uv", "sync"]
    assert sorted(sync[2:]) == sorted(
        ["--locked", "--extra", "app", "--link-mode", "copy"]
    )
    assert sync[sync.index("--extra") + 1] == "app"
    assert sync[sync.index("--link-mode") + 1] == "copy"
    assert hooks == ["uv", "run", "--no-sync", "prek", "install"]
    assert run_arguments
    assert all(arguments and arguments[0] == "--no-sync" for arguments in run_arguments)


def _static_members(justfile: str) -> list[str]:
    """`static`'s dependency list, with `just`'s backslash continuation joined."""
    static = re.search(
        r"^static:(?P<dependencies>[^\n]*)$",
        justfile.replace("\\\n", ""),
        re.MULTILINE,
    )
    assert static
    return static["dependencies"].split()


def _prek_hook_blocks(config: str) -> list[str]:
    """Each hook's own slice of the config, split at the `- id:` that opens it.

    Per-hook, not per-file: a whole-file `count(...)` cannot tell one hook carrying
    a setting twice from two hooks carrying it once, which is the shape of mistake
    a config edit actually makes.
    """
    _, _, body = config.partition("hooks:\n")
    blocks = [
        block
        for block in re.split(r"\n(?=\s*- id: )", body)
        if re.match(r"^\s*- id: ", block)
    ]
    # One indentation for all of them. A block at another level is a different node
    # in the document, and prek would not run it as a hook.
    indents = {len(block) - len(block.lstrip(" ")) for block in blocks}
    assert len(indents) == 1, f"hook blocks sit at {len(indents)} indentation levels"
    return blocks


def test_prek_hooks_delegate_to_focused_just_recipes() -> None:
    """One hook per `static` member, derived from both files rather than restated.

    The recipe list and the hook list both live in the tree, so a test that writes
    either one down again is a hand-maintained mirror and a literal hook count is a
    number kept in step by memory -- exactly what ADR 0098 §1c calls a defect. What
    is derived is the *correspondence*: every gate `just verify` reaches is a
    commit-time hook, and no hook runs something `just verify` does not.

    STATIC_GATES is deliberately not derived. Two files agreeing with each other
    says nothing when a gate is deleted from both, and which gates this repository
    must not lose is a judgement, not a fact any file states.
    """
    justfile = (ROOT / "justfile").read_text()
    config = (ROOT / ".pre-commit-config.yaml").read_text()

    members = _static_members(justfile)
    assert STATIC_GATES <= set(members), "a static gate was deleted"
    for member in members:
        assert f"\n{member}:" in justfile, f"static depends on undefined {member!r}"

    blocks = _prek_hook_blocks(config)
    entries = []
    for block in blocks:
        identifier = re.search(r"^ *- id: (\S+)$", block, re.MULTILINE)
        entry = re.search(r"^ +entry: just (\S+)$", block, re.MULTILINE)
        assert entry, f"hook does not delegate to a just recipe: {block!r}"
        # The id is the recipe, so `SKIP=<id>` and `prek run <id>` name the gate
        # the reader thinks they name. Swap the two and the wrong gate is skipped.
        assert identifier and identifier[1] == entry[1]
        # Each setting as its own key, not the string anywhere in the block.
        assert len(re.findall(r"^ +pass_filenames: false$", block, re.MULTILINE)) == 1
        # `entry` is only executed when the hook is a system hook that always has
        # files to run on. `language: pygrep`, `stages: [manual]` and `exclude: .*`
        # each leave the recipe unrun while the entry line still reads correctly.
        assert len(re.findall(r"^ +language: system$", block, re.MULTILINE)) == 1
        narrowing = re.search(
            r"^ +(stages|exclude|files|types|types_or|always_run):", block, re.MULTILINE
        )
        assert narrowing is None, f"hook narrows when it must always run: {narrowing}"
        entries.append(entry[1])

    assert config.count("repo: local") == 1
    assert sorted(entries) == sorted(members)
    assert "entry: uv run" not in config


def test_secret_baseline_is_an_exact_reviewed_allowlist() -> None:
    with (ROOT / ".secrets.baseline").open("rb") as file:
        baseline = json.load(file)

    results = baseline["results"]
    assert {
        path: len(findings) for path, findings in results.items()
    } == BASELINED_FINDINGS
    assert baseline["filters_used"] == SECRET_FILTERS
    excluded_paths = baseline.get("exclude", {})
    assert not any(
        path == "tests" or path.startswith("tests/") for path in excluded_paths
    )


def _hex(seed: str, size: int) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:size]


def test_secret_baseline_line_filter_is_narrow(tmp_path: Path) -> None:
    """Only exact evidence-digest lines escape the scan; every near miss is reported."""
    aws_shaped = "AKIA" + "Q7" * 8
    lines = [
        f'  "tested_commit": "{_hex("a", 40)}",',
        f'  "closure_fingerprint": "{_hex("b", 64)}"',
        f'  "tested_commit_hash": "{_hex("c", 40)}",',
        f'  "tested_commit": "{_hex("d", 41)}",',
        f'  "closure_fingerprint": "{_hex("e", 64).upper()}"',
        f'  "closure_fingerprint": "{_hex("f", 64)}", "note": "x"',
        f'  "tested_commit": "{aws_shaped}",',
    ]
    (tmp_path / "probe.json").write_text("\n".join(lines) + "\n")
    shutil.copyfile(ROOT / ".secrets.baseline", tmp_path / ".secrets.baseline")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "detect_secrets.pre_commit_hook",
            "--baseline",
            ".secrets.baseline",
            "--no-verify",
            "--json",
            "--",
            "probe.json",
        ],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    reported = json.loads(result.stdout)["results"]["probe.json"]
    assert {finding["line_number"] for finding in reported} == {3, 4, 5, 6, 7}


def test_secret_scanner_treats_option_shaped_names_as_files(tmp_path: Path) -> None:
    (tmp_path / "--exclude-files").write_text("")
    (tmp_path / "credential.txt").write_text(
        'password = "option-probe-48"\n'  # pragma: allowlist secret
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "detect_secrets.pre_commit_hook",
            "--no-verify",
            "--",
            "--exclude-files",
            "credential.txt",
        ],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 1
    assert "credential.txt:1" in result.stdout


@pytest.mark.parametrize("planted", [None, "00-credential.txt", "zz-credential.txt"])
def test_secret_scan_fan_out_fails_when_any_chunk_reports(
    tmp_path: Path, just_recipes, planted: str | None
) -> None:
    """The recipe's own xargs fan-out surfaces a finding from its first or last chunk."""
    (secrets,) = _recipe_commands(just_recipes, "secrets")
    fan_out = secrets[secrets.index("xargs") : secrets.index("uv")]
    chunk = int(fan_out[fan_out.index("-n") + 1])
    names = [f"clean-{number:04}.txt" for number in range(chunk * 2)]
    for name in names:
        (tmp_path / name).write_text("plain text\n")
    if planted:
        names = sorted([*names, planted])
        (tmp_path / planted).write_text(
            'password = "fan-out-probe-48"\n'  # pragma: allowlist secret
        )

    result = subprocess.run(
        [
            *fan_out,
            sys.executable,
            "-m",
            "detect_secrets.pre_commit_hook",
            "--no-verify",
            "--",
        ],
        input="".join(f"{name}\0" for name in names),
        cwd=tmp_path,
        capture_output=True,
        check=False,
        text=True,
    )

    # GNU xargs reports a failed invocation as 123 and BSD xargs as 1.
    assert (result.returncode != 0) is bool(planted), result.stdout + result.stderr
    assert ("credential.txt:1" in result.stdout) is bool(planted)
    if planted:
        assert f"{planted}:1" in result.stdout


def test_github_ci_uses_the_local_gates_with_least_privilege() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()

    assert "pull_request:" in workflow
    assert re.search(r"push:\n\s+branches:\s+\[main\]", workflow)
    assert re.search(r"schedule:\n\s+- cron: '[^']+'", workflow)
    assert "workflow_dispatch:" not in workflow
    permissions = re.search(
        r"^permissions:\n(?P<body>(?:  .+\n)+)\n", workflow, re.MULTILINE
    )
    assert permissions
    assert permissions["body"] == "  contents: read\n"
    assert workflow.count("permissions:") == 1
    assert "cancel-in-progress: true" in workflow
    assert workflow.count("runs-on: ubuntu-24.04") == 4
    assert "runs-on: ${{ matrix.runner }}" in workflow
    assert re.findall(
        r"^    timeout-minutes: (\d+)$", _job_body(workflow, "ci"), re.MULTILINE
    ) == ["30"]
    assert "timeout-minutes: 5" in workflow
    _assert_action_pins(workflow, CI_ACTIONS)
    assert "persist-credentials: false" in workflow
    assert workflow.count('version: "0.13.8"') == 7
    assert 'just-version: "1.58.0"' in workflow
    for command in (
        "just setup",
        'just verify-collected "$TEST_PYTHON"',
        "UV_NO_SYNC=1 uv run --no-sync prek run --all-files",
    ):
        assert f"run: {command}" in workflow
    final = _job_body(workflow, "ci")
    verification = final.index('run: just verify-collected "$TEST_PYTHON"')
    upload = final.index("uses: actions/upload-artifact@")
    assert verification < upload
    assert "needs: [static, test-groups]" in final
    assert (
        "name: release-wheel-${{ matrix.architecture }}-py${{ matrix.python-version }}"
        in workflow
    )
    assert "path: dist/*.whl" in workflow
    assert "if-no-files-found: error" in workflow
    assert "retention-days: 7" in workflow
    assert "dist/*.tar.gz" not in workflow
    assert "id-token: write" not in workflow
    assert "PYPI" not in workflow.upper()


@pytest.mark.parametrize(
    "decoy",
    [
        "  unrelated:\n    timeout-minutes: 30\n",
        "#  unrelated:\n#    timeout-minutes: 30\n",
    ],
)
def test_ci_budget_requires_the_named_active_job(monkeypatch, decoy: str) -> None:
    workflow_path = ROOT / ".github/workflows/ci.yml"
    workflow = workflow_path.read_text()
    ci = _job_body(workflow, "ci")
    invalid_ci = re.sub(
        r"^    timeout-minutes: \d+$", "    timeout-minutes: 20", ci, flags=re.MULTILINE
    )
    invalid_workflow = workflow.replace(ci, invalid_ci, 1) + "\n" + decoy
    read_text = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path, *args, **kwargs: (
            invalid_workflow
            if path == workflow_path
            else read_text(path, *args, **kwargs)
        ),
    )

    with pytest.raises(AssertionError):
        test_github_ci_uses_the_local_gates_with_least_privilege()


def _checkout_settings(workflow: str) -> list[str]:
    return re.findall(
        r"uses: actions/checkout@[^\n]+\n"
        r"        with:\n"
        r"(?P<settings>(?:          [^\n]+\n)+)",
        workflow,
    )


def test_only_the_source_building_ci_job_fetches_full_history() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    active, _ = _inactive_ppc64le_job(workflow)
    settings = _checkout_settings(active)
    assert len(settings) == 7
    full = [item for item in settings if "fetch-depth: 0\n" in item]
    assert len(full) == 3
    for name in ("static", "test-groups", "ci"):
        assert "fetch-depth: 0\n" in _checkout_settings(_job_body(active, name))[0]
    assert sum("fetch-depth" in item for item in settings) == 3
    assert all("persist-credentials: false\n" in item for item in settings)


def test_dirty_project_commands_do_not_rebuild_editable_metadata(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _copy_tracked_project(project)
    # No commit, so no hook runs (#237); the version is not asserted here, so the
    # commit-less repository's `0.1.dev0` version is fine (ADR 0250). The repository and
    # the staged index are needed because `prek run --all-files` resolves its file list
    # through `git ls-files`. No hooks-path override here -- `prek run` executes the
    # hooks declared in .pre-commit-config.yaml and never consults core.hooksPath.
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main"], cwd=project, check=True
    )
    subprocess.run(["git", "add", "."], cwd=project, check=True)
    environment = {**os.environ, "UV_LINK_MODE": "copy", "UV_NO_PROGRESS": "1"}
    # CI exports this for hooks; it must not mask a missing recipe --no-sync.
    environment.pop("UV_NO_SYNC", None)
    subprocess.run(
        ["uv", "sync", "--locked", "--extra", "app"],
        cwd=project,
        check=True,
        capture_output=True,
        env=environment,
        text=True,
        timeout=180,
    )
    with (project / "pyproject.toml").open("a", encoding="utf-8") as file:
        file.write("\n# dirty command regression\n")

    lint = subprocess.run(
        ["just", "lint"],
        cwd=project,
        check=False,
        capture_output=True,
        env=environment,
        text=True,
        timeout=180,
    )
    # The structural guards cover every hook/recipe; required full hook runs
    # exercise their gates separately. One real hook covers this launch path.
    hooks = subprocess.run(
        ["uv", "run", "prek", "run", "lint", "--all-files", "--verbose"],
        cwd=project,
        check=False,
        capture_output=True,
        env={**environment, "UV_NO_SYNC": "1"},
        text=True,
        timeout=180,
    )

    lint_output = lint.stdout + lint.stderr
    hooks_output = hooks.stdout + hooks.stderr
    assert lint.returncode == 0, lint_output
    assert "All checks passed" in lint.stdout
    assert "Building hmcpctl" not in lint_output
    assert hooks.returncode == 0, hooks_output
    assert "Ruff lint" in hooks.stdout
    # Successful hook output goes to stdout and is hidden without --verbose.
    assert "All checks passed" in hooks.stdout
    assert "Building hmcpctl" not in hooks_output


def test_github_ci_uses_a_bounded_native_architecture_matrix() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    active_workflow, _ = _inactive_ppc64le_job(workflow)

    expected_matrix = "        include:\n" + "".join(
        f"          - architecture: {architecture}\n"
        f"            runner: {runner}\n"
        f'            python-version: "{version}"\n'
        for architecture, runner, version in NATIVE_MATRIX
    )
    for name in ("static", "ci"):
        matrix = re.search(
            r"^      matrix:\n(?P<body>.*?)(?=^    steps:)",
            _job_body(active_workflow, name),
            re.MULTILINE | re.DOTALL,
        )
        assert matrix and matrix["body"] == expected_matrix
    assert (
        "name: ${{ matrix.architecture }} / Python "
        "${{ matrix.python-version }} / verify" in workflow
    )
    assert "      fail-fast: false\n      matrix:\n" in active_workflow
    assert "python-version: ${{ matrix.python-version }}" in workflow
    assert "run: just verify-runtime\n" not in active_workflow
    assert active_workflow.count('run: just verify-collected "$TEST_PYTHON"\n') == 1
    assert not re.search(r"^  ppc64le:", active_workflow, re.MULTILINE)
    assert "docker/setup-qemu-action" not in active_workflow
    assert "architecture: [amd64, arm64]" not in workflow


def test_github_ci_smokes_each_retained_wheel_in_a_fresh_environment() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    active_workflow, _ = _inactive_ppc64le_job(workflow)
    body = _job_body(active_workflow, "wheel-smoke")

    matrix = re.search(
        r"^      matrix:\n(?P<body>.*?)(?=^    steps:)",
        body,
        re.MULTILINE | re.DOTALL,
    )
    assert matrix
    expected_matrix = "        include:\n" + "".join(
        f"          - architecture: {architecture}\n"
        f"            runner: {runner}\n"
        f'            python-version: "{version}"\n'
        for architecture, runner, version in NATIVE_MATRIX
    )
    assert "    needs: ci\n" in body
    assert (
        "    name: ${{ matrix.architecture }} / Python "
        "${{ matrix.python-version }} / wheel smoke\n" in body
    )
    assert "      fail-fast: false\n" in body
    assert matrix["body"] == expected_matrix
    assert "    runs-on: ${{ matrix.runner }}\n" in body
    assert "    timeout-minutes: 10\n" in body
    assert (
        "uses: actions/download-artifact@"
        "9000827ccba6bdab643e8b6fd33ac0654aef8333  # v8.0.2" in body
    )
    assert (
        "name: release-wheel-${{ matrix.architecture }}-py"
        "${{ matrix.python-version }}" in body
    )
    assert "path: dist" in body
    assert "merge-multiple:" not in body
    assert "UV_PYTHON: ${{ matrix.python-version }}" in body
    assert "uv run --no-project python scripts/smoke_release_wheel.py dist" in body
    # The wheel filename carries the derived version into each leg's log (ADR 0250).
    assert 0 <= body.find("run: ls -l dist\n") < body.index("smoke_release_wheel.py")
    assert "wheels=(dist/*.whl)" not in body
    assert "just setup" not in body
    assert "uv sync" not in body
    assert "pip install -e" not in body
    assert not re.search(r"^  ppc64le:", active_workflow, re.MULTILINE)


def test_github_ci_exercises_the_installed_public_api_without_app_dependencies() -> (
    None
):
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    active_workflow, _ = _inactive_ppc64le_job(workflow)
    body = _job_body(active_workflow, "library-wheel-smoke")

    assert "    needs: ci\n" in body
    assert "    name: amd64 / Python 3.13 / library wheel smoke\n" in body
    assert "    runs-on: ubuntu-24.04\n" in body
    assert '          python-version: "3.13"\n' in body
    assert "name: release-wheel-amd64-py3.13" in body
    assert "uv pip install --python .library-wheel-venv/bin/python" in body
    assert '            "${wheels[0]}"' in body
    assert (
        "from hmcpctl.operations.inventory.capacity import CapacitySummary, fetch_capacity_report"
        in body
    )
    assert "import hmcpctl.api" not in body
    for package in ("fastmcp", "mcp", "rich", "typer"):
        assert f'assert find_spec("{package}") is None' in body
    # PEP 561: the marker is asserted against the installed distribution, so a
    # build-configuration regression that omits it fails this job.
    assert 'assert (package_path.parent / "py.typed").is_file(), package_path' in body
    # Presence is not usability: a second step makes a PEP 561-enforcing checker
    # read the installed distribution, and fails on the diagnostic that means
    # the marker was not read. Both directions are asserted so the gate cannot
    # pass vacuously against an untyped package.
    assert "--python-executable .library-wheel-venv/bin/python" in body
    assert "grep -q 'import-untyped' probe.txt" in body
    assert "grep -q 'attr-defined' probe.txt" in body
    assert "class FakeHMC:" in body
    assert "async def list_system_summaries(" in body
    assert "async def get_managed_system(" in body
    assert "async def list_logical_partitions(" in body
    assert "asyncio.run(fetch_capacity_report(FakeHMC()))" in body
    assert "CapacitySummary(" in body
    assert 'system_name="p10"' in body
    assert "assert report ==" in body
    for field in ("total_memory_mib", "assigned_memory_mib", "free_memory_mib"):
        assert f"{field}=" in body
        assert field.replace("_mib", "_mb") not in body
    assert "[app]" not in body
    assert "uv export" not in body
    assert "--no-deps" not in body
    assert "scripts/smoke_mcp.py" not in body
    assert "pip install -e" not in body


def test_library_guide_separates_core_and_domain_imports() -> None:
    readme = (ROOT / "docs/python-api.md").read_text()
    assert "from hmcpctl.api import HMCClient, HMCConfig" in readme
    assert (
        "from hmcpctl.operations.inventory.capacity import fetch_capacity_report"
        in readme
    )
    assert "await fetch_capacity_report(hmc)" in readme
    assert " hmc_capacity_report" not in readme


def test_github_ci_exercises_each_declared_range_floor() -> None:
    """ADR 0068: a declared range is a claim only if its low end is exercised."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    active_workflow, _ = _inactive_ppc64le_job(workflow)
    body = _job_body(active_workflow, "library-range-floors")

    assert "    needs: ci\n" in body
    assert "    name: amd64 / Python 3.13 / library range floors\n" in body
    # The floors are derived from the declaration, never transcribed: a new or
    # widened runtime range is floor-tested without touching this job.
    assert 'with open("pyproject.toml", "rb") as file:' in body
    assert "--requirements .range-floors.txt" in body
    assert '            "${wheels[0]}"' in body
    assert "uv venv" in body
    # The exercised surface is the bare installed API, not the app extra.
    assert (
        "from hmcpctl.operations.inventory.capacity import CapacitySummary, fetch_capacity_report"
        in body
    )
    assert "CapacitySummary(" in body
    for field in ("total_memory_mib", "assigned_memory_mib", "free_memory_mib"):
        assert f"{field}=" in body
        assert field.replace("_mib", "_mb") not in body
    assert "[app]" not in body
    assert "scripts/smoke_mcp.py" not in body
    # Held here since narrowing the library-wheel-smoke match stopped its body
    # from spilling into this job and covering these incidentally.
    assert "uv export" not in body
    assert "--no-deps" not in body
    assert "pip install -e" not in body
    assert "import hmcpctl.api" not in body


def test_the_floor_derivation_covers_every_declared_range(tmp_path: Path) -> None:
    """Run the workflow's derivation snippet against pyproject.toml itself."""
    from test_supply_chain import LIBRARY_DEPENDENCIES, RANGED_REQUIREMENT

    with (ROOT / "pyproject.toml").open("rb") as file:
        dependencies = tomllib.load(file)["project"]["dependencies"]

    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    step = re.search(
        r"Derive every declared range's floor.*?<<'PY'\n(?P<script>.*?)\n {10}PY",
        workflow,
        re.DOTALL,
    )
    assert step, "floor-derivation heredoc not found in ci.yml"
    script = textwrap.dedent(step["script"])

    shutil.copy2(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    (tmp_path / "_derive_floors.py").write_text(script)
    result = subprocess.run(
        [sys.executable, "_derive_floors.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    expected = {
        f"{match['name']}=={match['floor']}"
        for spec in dependencies
        if (match := RANGED_REQUIREMENT.fullmatch(spec))
    }
    derived = set((tmp_path / ".range-floors.txt").read_text().splitlines())
    assert derived == expected
    assert {line.split("==")[0] for line in derived} == set(LIBRARY_DEPENDENCIES)


def test_github_ci_retains_an_inactive_bounded_ppc64le_job() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    dockerfile = (ROOT / ".github" / "containers" / "ppc64le.Dockerfile").read_text()
    active_workflow, retained_job = _inactive_ppc64le_job(workflow)

    job = re.search(
        r"^ppc64le:\n(?P<body>.*)\Z",
        retained_job,
        re.MULTILINE | re.DOTALL,
    )
    assert job
    body = job["body"]
    assert "ppc64le" not in active_workflow
    assert "runs-on: ubuntu-24.04" in body
    assert "timeout-minutes: 30" in body
    assert "platforms: ppc64le" in body
    assert f"image: {QEMU_IMAGE}" in body
    assert "cache-image: false" in body
    assert "persist-credentials: false" in body
    assert "secrets." not in body
    assert "github.token" not in body
    assert "GITHUB_TOKEN" not in body
    assert "SSH_AUTH_SOCK" not in body
    assert "AWS_" not in body
    assert "GOOGLE_" not in body
    assert "AZURE_" not in body
    assert body.count("--platform linux/ppc64le") == 2
    assert '--mount type=bind,source="$GITHUB_WORKSPACE",target=/workspace' in body
    assert "-e " not in body
    assert "/var/run/docker.sock" not in body

    assert dockerfile.startswith(f"FROM {PPC64LE_BASE}\n")
    assert "uv_version=0.13.8" in dockerfile
    assert "uv-powerpc64le-unknown-linux-gnu.tar.gz" in dockerfile
    assert UV_PPC64LE_SHA256 in dockerfile
    assert "ubuntu_snapshot=20260813T000000Z" in dockerfile
    assert "old_uri=http://ports.ubuntu.com/ubuntu-ports/" in dockerfile
    assert "https://snapshot.ubuntu.com/ubuntu/${ubuntu_snapshot}/" in dockerfile
    bootstrap_add = (
        "ADD --checksum=sha256:6bac2a01979e210d9eac1d4d56747ec7"
        "09ea60654744d66705dc3c36e7629e50 \\\n"
        "    https://snapshot.ubuntu.com/ubuntu/20260813T000000Z/pool/main/c/"
        "ca-certificates/ca-certificates_20260601~24.04.1_all.deb \\\n"
        "    /tmp/ca-certificates.deb\n"
    )
    bootstrap_chain = (
        "    && dpkg --unpack /tmp/ca-certificates.deb \\\n"
        "    && cat /usr/share/ca-certificates/mozilla/*.crt "
        "> /etc/ssl/certs/ca-certificates.crt \\\n"
        "    && apt-get update \\\n"
        "    && DEBIAN_FRONTEND=noninteractive \\\n"
        "        apt-get install --yes --no-remove --no-install-recommends "
        "--fix-broken \\\n"
    )
    toolchain_install = (
        "    && DEBIAN_FRONTEND=noninteractive \\\n"
        "        apt-get install --yes --no-remove --no-install-recommends \\\n"
        "        ca-certificates \\\n"
    )
    add_pattern = re.compile(f"^{re.escape(bootstrap_add)}", re.MULTILINE)
    assert add_pattern.search(dockerfile)
    assert bootstrap_chain in dockerfile
    assert toolchain_install in dockerfile
    assert not add_pattern.search(
        dockerfile.replace("--checksum=sha256:", "# checksum=")
    )
    assert bootstrap_chain not in dockerfile.replace(
        "/etc/ssl/certs/ca-certificates.crt", "/tmp/ca-certificates.crt"
    )
    assert "ubuntu_sources=/etc/apt/sources.list.d/ubuntu.sources" in dockerfile
    assert dockerfile.count("grep -Fxc") == 2
    assert dockerfile.count('"${ubuntu_sources}" || true)" = 2') == 2
    assert '! grep -Fq "${old_uri}" "${ubuntu_sources}"' in dockerfile
    assert "python3" in dockerfile
    assert "rust_version=1.97.1" in dockerfile
    assert "rustup_sha256=" in dockerfile
    assert "ARG " not in dockerfile
    expected_cmd = (
        'CMD ["bash", "-euo", "pipefail", "-c", \\\n'
        r'    "architecture=$(uname -m) && echo \"runtime architecture: ${architecture}\" '
        r"&& test \"${architecture}\" = \"ppc64le\" "
        "&& git config --global --add safe.directory /workspace "
        "&& uv sync --locked --no-install-package prek "
        '&& UV_NO_SYNC=1 just verify"]\n'
    )
    assert dockerfile.endswith(expected_cmd)
    assert "just setup" not in dockerfile
    assert dockerfile.count("just verify") == 1
    assert "COPY" not in dockerfile
    assert "rm -rf" not in dockerfile


def test_coverage_combiner_accepts_exactly_the_ci_matrix_versions() -> None:
    """A matrix leg the combiner rejects fails only in its hosted verify job."""
    spec = importlib.util.spec_from_file_location(
        "run_tests", ROOT / "scripts" / "run_tests.py"
    )
    assert spec and spec.loader
    run_tests = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_tests)

    assert list(run_tests.SUPPORTED_PYTHONS) == SUPPORTED_PYTHONS


def test_scheduled_job_checks_the_same_explicit_versions() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()

    drift_job = re.search(
        r"^  python-support-drift:\n(?P<body>.*)", workflow, re.MULTILINE | re.DOTALL
    )
    assert drift_job
    body = drift_job["body"]
    assert "if: github.event_name == 'schedule'" in body
    assert "timeout-minutes: 5" in body
    command = re.search(
        r"run: uv run --no-project python scripts/check_python_support.py "
        r"(?P<args>[^\n]+)",
        body,
    )
    assert command
    assert command["args"].split() == SUPPORTED_PYTHONS
    assert "just verify" not in body


DEVELOPMENT_STACK_HEADING = "## Stack"
DEVELOPMENT_STACK_NEXT = "## Setup"
PYTHON_FLOOR_CLAIMS = ("Python ≥3.11", "stable, non-EOL CPython release")


def _development_stack(readme: str) -> str:
    """Return the body of development guide's '## Stack' section.

    Heading *order* is asserted, not mere presence: without it a renamed or reordered
    heading makes the second split return the rest of the file and the slice stops
    being a section.
    """
    for heading in (DEVELOPMENT_STACK_HEADING, DEVELOPMENT_STACK_NEXT):
        assert heading in readme, f"development guide has no '{heading}' heading"
    assert readme.index(DEVELOPMENT_STACK_HEADING) < readme.index(
        DEVELOPMENT_STACK_NEXT
    ), (
        f"development guide must keep '{DEVELOPMENT_STACK_HEADING}' before '{DEVELOPMENT_STACK_NEXT}'"
    )
    return readme.split(DEVELOPMENT_STACK_HEADING, 1)[1].split(
        DEVELOPMENT_STACK_NEXT, 1
    )[0]


def test_python_policy_metadata_is_aligned() -> None:
    with (ROOT / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)
    with (ROOT / "uv.lock").open("rb") as file:
        lockfile = tomllib.load(file)

    assert project["project"]["requires-python"] == ">=3.11"
    assert (ROOT / ".python-version").read_text().strip() == "3.11"
    assert lockfile["requires-python"] == ">=3.11"
    stack = _development_stack((ROOT / "docs/development.md").read_text())
    for claim in PYTHON_FLOOR_CLAIMS:
        assert claim in stack, f"'{DEVELOPMENT_STACK_HEADING}' must state {claim!r}"


def test_python_floor_relocated_out_of_the_stack_section_is_caught() -> None:
    """The negative variant: the floor stays in the development guide but leaves '## Stack'."""
    readme = (ROOT / "docs/development.md").read_text()
    stack = _development_stack(readme)
    relocated = readme.replace(stack, "\n\n", 1).replace(
        "## Testing\n", f"## Testing\n{stack}", 1
    )

    assert all(claim in relocated for claim in PYTHON_FLOOR_CLAIMS)
    moved = _development_stack(relocated)
    assert [claim for claim in PYTHON_FLOOR_CLAIMS if claim in moved] == []


def test_scorecard_workflow_is_bounded_and_uses_least_privilege() -> None:
    workflow = (ROOT / ".github" / "workflows" / "scorecard.yml").read_text()

    assert re.search(r"push:\n\s+branches:\s+\[main\]", workflow)
    assert re.search(r"schedule:\n\s+- cron: '[^']+'", workflow)
    assert "pull_request:" not in workflow
    assert "permissions: read-all" in workflow
    assert workflow.count("permissions:") == 2
    job_permissions = re.search(
        r"^    permissions:\n(?P<body>(?:      .+\n)+)\n", workflow, re.MULTILINE
    )
    assert job_permissions
    assert job_permissions["body"] == (
        "      contents: read\n      security-events: write\n      id-token: write\n"
    )
    assert "runs-on: ubuntu-24.04" in workflow
    assert "timeout-minutes: 10" in workflow


def test_scorecard_workflow_pins_actions_and_retains_results() -> None:
    workflow = (ROOT / ".github" / "workflows" / "scorecard.yml").read_text()

    _assert_action_pins(workflow, SCORECARD_ACTIONS)
    assert "persist-credentials: false" in workflow
    assert "results_file: results.sarif" in workflow
    assert "results_format: sarif" in workflow
    assert "publish_results: true" in workflow
    assert "name: scorecard-results" in workflow
    assert "path: results.sarif" in workflow
    assert "retention-days: 5" in workflow
    assert "sarif_file: results.sarif" in workflow


# --------------------------------------------------------------------------- #
# coverage gate (#240)
#
# The gate declared 90% but compared the total rounded to coverage.py's default
# precision of 0, so 89.78% rounded to 90 and passed while pytest-cov printed
# FAIL from the unrounded total. These tests lock the fixed gate: two drive a
# generated project through a real pytest run, three guard the configuration
# that makes the comparison exact.
# --------------------------------------------------------------------------- #

GATE_STATEMENTS = 1000
# coverage.py excludes this comment from the denominator with no configuration
# at all, so it shrinks the measured total without covering anything. Written
# as a literal rather than read from coverage.config: that module is private
# (CoverageConfig is not exported from the package), coverage is not a declared
# dependency here -- it arrives transitively through pytest-cov -- and an import
# at module scope turns a resolution change into a collection error that takes
# every test in this file with it.
NO_COVER_PRAGMA = re.compile(r"#\s*pragma:?\s*no\s*cover", re.IGNORECASE)
# Lines allowed to carry one anyway. Empty on purpose: the point is that
# widening it is a reviewed diff, not that it can never happen.
REVIEWED_NO_COVER: frozenset[str] = frozenset()
# Anything that runs the package-wide suite, and therefore the gate.
GATE_INVOCATIONS = ("pytest", "just test", "just verify")


def _starts_a_block(line: str) -> bool:
    """A workflow step (a `- ` list item) or a justfile recipe header (column 0)."""
    if line.strip().startswith("- "):
        return True
    return bool(line) and not line[0].isspace() and not line.startswith("#")


def _gate_blocks(text: str) -> list[tuple[int, list[str]]]:
    """Slice a justfile or workflow into the blocks that run the package-wide suite.

    A block runs from one header to the next: a workflow step and the keys under
    it, or a justfile recipe and its indented body. Returning the block rather
    than the whole file is what keeps the relocation rule off edits that have
    nothing to do with the test suite.
    """
    lines = text.splitlines()
    starts = [index for index, line in enumerate(lines) if _starts_a_block(line)]
    blocks = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        block = lines[start:end]
        if any(token in line for line in block for token in GATE_INVOCATIONS):
            blocks.append((start + 1, block))
    return blocks


def _project_toml() -> dict:
    with (ROOT / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)


def _coverage_gate() -> tuple[float, dict]:
    """Return the configured floor and the whole [tool.coverage.report] table.

    float, not int: int(90.9) truncates to 90, which would let the assertions
    below pass while the real floor -- and the diagnostic the child emits --
    had moved.
    """
    report = _project_toml()["tool"]["coverage"]["report"]
    return float(report["fail_under"]), report


def _write_gate_project(root: Path, report: dict, covered: int) -> None:
    """Build a package of exactly GATE_STATEMENTS statements, `covered` executed."""
    total = GATE_STATEMENTS
    assert 0 < covered < total
    package = root / "gatepkg"
    package.mkdir()
    package.joinpath("covered.py").write_text(
        "".join(f"v{i} = {i}\n" for i in range(1, covered - 1))
    )
    package.joinpath("uncovered.py").write_text(
        "def never_called():\n"
        + "".join(f"    w{i} = {i}\n" for i in range(1, total - covered + 1))
    )
    package.joinpath("__init__.py").write_text("from . import covered, uncovered\n")
    tests = root / "tests"
    tests.mkdir()
    tests.joinpath("test_gate.py").write_text(
        "def test_touch():\n    import gatepkg.covered\n    assert gatepkg.covered.v1 == 1\n"
    )
    # json.dumps, not repr: repr(True) is "True", which is not valid TOML.
    report_toml = "\n".join(
        f"{key} = {json.dumps(value)}" for key, value in sorted(report.items())
    )
    root.joinpath("pyproject.toml").write_text(
        "[project]\n"
        'name = "gatepkg"\n'
        'version = "0.0.0"\n'
        "\n"
        "[tool.pytest.ini_options]\n"
        'pythonpath = ["."]\n'
        'addopts = "--cov=gatepkg --cov-report="\n'
        "\n"
        "[tool.coverage.run]\n"
        "branch = true\n"
        "\n"
        "[tool.coverage.report]\n" + report_toml + "\n"
    )


def _run_gate_project(root: Path) -> "subprocess.CompletedProcess[str]":
    # An exported PYTEST_ADDOPTS=--no-cov (or a COVERAGE_RCFILE left over from
    # debugging) would otherwise decide the child's coverage instead of the
    # generated project, reddening this test for an unrelated reason.
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTEST_ADDOPTS", "COVERAGE_RCFILE", "COVERAGE_FILE"}
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=root,
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=180,
    )


def test_coverage_gate_declares_one_exact_floor() -> None:
    floor, report = _coverage_gate()
    project = _project_toml()
    addopts = project["tool"]["pytest"]["ini_options"]["addopts"]

    assert floor == 90.5
    assert report["precision"] >= 2
    assert project["tool"]["coverage"]["run"] == {"branch": True}
    # Without a measured source nothing consults fail_under at all. Token, not
    # substring: "--cov=hmcpctl/config.py" contains "--cov=hmcpctl" and would
    # narrow the measured source to one file, giving a total near 100%.
    assert "--cov=hmcpctl" in addopts.split()
    assert "--cov-report=" in addopts.split()
    assert "term-missing" not in addopts
    # Each of these silently disarms the gate: a command-line floor or precision
    # overrides the configured one, --no-cov switches measurement off, and
    # --cov-config sends coverage.py to a different file entirely.
    for flag in (
        "--cov-fail-under",
        "--no-cov",
        "--cov-precision",
        "--cov-config",
        "--cov-branch",
        "--cov-no-branch",
    ):
        assert flag not in addopts, flag
    # A denominator key disarms the gate without touching the floor: it drops
    # statements from the total rather than covering them. Measured on the probe
    # package at 899/1000 covered, floor 90, each key added on its own:
    # omit -> 898/898 100.00% exit 0, exclude_also -> 898/898 100.00% exit 0,
    # include -> 897/897 100.00% exit 0. The same names live in both sections,
    # so both are rejected by the same rule -- coverage.py accepts omit and
    # include under [tool.coverage.run] and omit, include, exclude_lines and
    # exclude_also under [tool.coverage.report].
    for section in ("run", "report"):
        for key in project["tool"]["coverage"].get(section, {}):
            assert key not in {"omit", "include"} and not key.startswith("exclude"), (
                f"[tool.coverage.{section}] {key} shrinks the measured denominator, "
                f"so the total can reach 100% with the floor untouched. Widening the "
                f"freeze below does not admit it either. The source route to the same "
                f"effect is closed separately, by the no-cover scan."
            )
    # The freeze is broader than the rejection above, and deliberately so.
    # coverage.py accepts seventeen keys in [tool.coverage.report], and
    # enumerating every harmful one means betting the enumeration stays complete
    # across versions -- partial_also and partial_branches already bite the
    # moment anyone adds --cov-branch. A display-only key is not a threat, but
    # it is also not free: it is one line here to add it deliberately.
    assert set(report) == {"fail_under", "precision"}, (
        f"[tool.coverage.report] is frozen to the coverage gate's two keys; got "
        f"{sorted(report)}. A key the rejection above allows may be added -- add "
        f"it here too, in the same commit, so the gate's configuration stays "
        f"reviewed. Widening this set does not admit a denominator key, because "
        f"the rejection above runs first."
    )


def test_coverage_gate_denominator_is_not_shrunk_in_source() -> None:
    """A no-cover pragma shrinks the denominator without touching pyproject.toml.

    The configuration rules above close the config-file route. This closes the
    source route, which is cheaper and needs no reviewed key: on the probe
    package at 899/1000 covered, a single `# pragma: no cover` on the uncovered
    function reports `TOTAL 898 0 100.00%` and exits 0 -- the same disarm
    `omit` produces, reached with pyproject.toml byte-identical.

    `exclude_lines = []` closes that route too (verified: back to
    `TOTAL 1000 101 89.90%`, exit 1) and is deliberately not the remedy. It is
    rejected by the rule above, and it would also unexclude `if TYPE_CHECKING:`
    and `...` stub bodies, which are excluded because they genuinely cannot run
    under test. Scanning the source closes the open-ended channel and leaves the
    two bounded ones alone.
    """
    offenders = [
        location
        for path in sorted((ROOT / "src" / "hmcpctl").rglob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if NO_COVER_PRAGMA.search(line)
        and (location := f"{path.relative_to(ROOT)}:{number}") not in REVIEWED_NO_COVER
    ]
    assert not offenders, (
        f"{', '.join(offenders)}: `# pragma: no cover` drops these statements "
        f"from the coverage total instead of covering them, so the reported "
        f"percentage stops describing the package. If a line genuinely cannot be "
        f"executed under test, add its `path:line` to REVIEWED_NO_COVER."
    )


def test_timing_recipes_reuse_the_configured_verification_graph(just_recipes) -> None:
    assert _recipe_commands(just_recipes, "test-timings") == [
        ["uv", "run", "--no-sync", "python", "scripts/run_tests.py", "--timings"]
    ]
    assert _recipe_commands(just_recipes, "verify-timings") == [
        ["HMCPCTL_TEST_TIMINGS=1", "just", "--time", "verify"]
    ]


def test_timing_runner_keeps_the_exact_coverage_gate(tmp_path: Path) -> None:
    floor, report = _coverage_gate()
    _write_gate_project(tmp_path, report, covered=round(10 * floor) - 1)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/run_tests.py"), "--timings"],
        check=False,
        cwd=tmp_path,
        env={**os.environ, "PYTEST_ADDOPTS": "--no-cov"},
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert result.returncode == 1
    assert "Required test coverage of 90.5% not reached" in result.stderr
    assert "slowest 30 durations" in result.stderr
    assert "configured coverage gate passed" not in result.stdout


def test_coverage_gate_is_not_defeated_at_the_invocation_sites() -> None:
    """The floor can be overridden from any pytest invocation, not just addopts.

    Scans every workflow and the whole justfile rather than one recipe, so a new
    recipe or a new workflow that runs pytest is covered too.

    --no-cov is held to a weaker rule than the other three, because it is the one
    flag with a legitimate use here: the addopts comment directs
    `pytest --no-cov <paths>` for a focused subset. Forbidding it outright would
    redden this test the first time someone adds a `just test-fast` recipe -- a
    false alarm whose natural remedy is deleting the assertion. So it is rejected
    only where no test path accompanies it.

    That heuristic is deliberately not the whole guard, because it is weakest
    exactly where it matters most: every test here lives under tests/, so
    `pytest -q --no-cov tests` in the `test` recipe would satisfy it while
    disabling the gate on a full-suite run. The recipe that runs the gate is
    therefore pinned exactly rather than pattern-matched.
    """
    sources = {"justfile": (ROOT / "justfile").read_text()}
    workflows = ROOT / ".github" / "workflows"
    for pattern in ("*.yml", "*.yaml"):
        for path in sorted(workflows.glob(pattern)):
            sources[path.name] = path.read_text()

    assert len(sources) >= 2
    # Same idiom as test_justfile_exposes_one_composed_verification_graph, which
    # pins `build` and `verify-artifacts` this way.
    assert (
        "\ntest:\n    uv run --no-sync python scripts/run_tests.py\n"
        in sources["justfile"]
    ), (
        "the `test` recipe body is pinned because it runs the package-wide coverage "
        "gate; any edit to it -- including one unrelated to coverage -- has to be "
        "made here too, so the gate cannot be disabled by a recipe change alone"
    )
    for name, text in sources.items():
        # COVERAGE_RCFILE is --cov-config delivered as an environment variable: a
        # committed `env:` on a workflow step or an `export` in a recipe redirects
        # coverage.py away from pyproject.toml, and fail_under and precision both
        # fall back to 0. A contributor's own local export is outside this scan and
        # is accepted; a committed one is exactly what it is here to catch.
        for flag in (
            "--cov-fail-under",
            "--cov-precision",
            "--cov-config",
            "--cov-branch",
            "--cov-no-branch",
            "COVERAGE_RCFILE",
        ):
            assert flag not in text, f"{name}: {flag}"
        # The one disarm vector that carries no forbidden token at all. coverage.py
        # opens its configuration relative to the working directory and does not walk
        # upward as pytest does for addopts, so a step that runs pytest from a
        # subdirectory still measures the package -- addopts survives -- but reads no
        # fail_under, falls back to 0, and prints no banner. Verified on this
        # repository: the same subset run exits 1 with the gate diagnostic from the
        # root and 0 from tests/.
        #
        # Scoped to the blocks that run the suite, not the whole file, and
        # deliberately so. `working-directory` is an ordinary Actions key -- a docs
        # build, a container build, a step scoped to a subdirectory -- and rejecting
        # it everywhere would redden a test named for the coverage gate on edits that
        # never touch the suite. That is a false alarm whose cheapest remedy is
        # deleting the assertion, which is how a guard dies. Inside a block that runs
        # the gate no exception is owed, because relocating it is never legitimate,
        # so both spellings are rejected outright. The residual is a job-level
        # `defaults.run.working-directory`, which sits outside any step block; it is
        # recorded in ADR 0034 rather than guarded here.
        for line_number, block in _gate_blocks(text):
            for token in ("working-directory", "cd "):
                offender = next((line for line in block if token in line), None)
                assert offender is None, (
                    f"{name}:{line_number}: `{token.strip()}` relocates a block that "
                    f"runs the package-wide suite ({offender.strip()}), and coverage.py "
                    f"reads its configuration relative to the working directory. The "
                    f"gate would measure the package, enforce no floor, and print no "
                    f"banner. Run the suite from the repository root."
                )
        for number, line in enumerate(text.splitlines(), start=1):
            if "--no-cov" in line:
                assert "tests" in line, (
                    f"{name}:{number}: --no-cov on a package-wide run"
                )


def test_pyproject_is_the_coverage_configuration_source() -> None:
    """Guard which files the gate is configured from -- pytest's and coverage.py's both.

    Two independent search orders have to land on pyproject.toml, and a file
    that merely exists can win either one.

    coverage.py tries .coveragerc, .coveragerc.toml, setup.cfg, tox.ini,
    pyproject.toml and stops at the first that reads; for the two .coveragerc
    forms merely existing is enough. An empty .coveragerc at the root disarms
    the gate with pyproject.toml byte-identical, and prints no FAIL banner
    either, because fail_under falls back to 0.

    pytest tries pytest.toml, .pytest.toml, pytest.ini, .pytest.ini,
    pyproject.toml, tox.ini, setup.cfg (_pytest/config/findpaths.py), and the
    first four win outright even when empty. That is the worse vector of the
    two: it takes --cov=hmcpctl out of addopts, so nothing is measured at all,
    fail_under is never consulted, and the run is indistinguishable from a
    project with no coverage configured. Verified against this repository --
    each of the four takes a subset run from exit 1 with a coverage table to
    exit 0 with none. tox.ini and setup.cfg are not vectors on the pytest side,
    because pyproject.toml precedes them in that order.

    Adding one of these files is an ordinary thing to do -- a marker, a
    filterwarnings entry -- which is exactly why the gate cannot rely on nobody
    doing it.
    """
    for name in (
        ".coveragerc",
        ".coveragerc.toml",
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
    ):
        assert not (ROOT / name).exists(), (
            f"{name} at the repository root overrides pyproject.toml and disarms the "
            f"coverage gate; keep the gate's configuration in pyproject.toml"
        )
    for name in ("setup.cfg", "tox.ini"):
        candidate = ROOT / name
        if candidate.exists():
            assert "[coverage:" not in candidate.read_text(), name


def test_coverage_gate_fails_a_total_that_rounds_up_to_the_floor(
    tmp_path: Path,
) -> None:
    """A total just under the floor must fail, not round up into passing.

    Built from the configured floor rather than fixed constants: with 1000
    statements and 10 * floor - 1 covered, the true total is floor - 0.1 percent,
    which rounds to the floor at coverage.py's default precision of 0.
    """
    floor, report = _coverage_gate()
    _write_gate_project(tmp_path, report, covered=round(10 * floor) - 1)

    result = _run_gate_project(tmp_path)

    # EXIT_TESTSFAILED exactly. A non-zero check would also pass on a syntax
    # error (1 or 2), on no tests collected (5), or on an unimportable pytest --
    # every way this harness can break -- so it would prove nothing about the gate.
    assert result.returncode == 1, result.stdout + result.stderr
    # Pins the measured total, the floor, and the precision in one string.
    # Formatted from the configured precision, not hardcoded: at precision = 3
    # pytest-cov emits "total of 89.900 is less than fail-under=90.000", and a
    # hardcoded string would redden this test for a change that strengthened the gate.
    digits = report["precision"]
    assert (
        f"Coverage failure: total of {floor - 0.1:.{digits}f} "
        f"is less than fail-under={floor:.{digits}f}" in result.stdout
    ), result.stdout


def test_coverage_gate_passes_a_total_exactly_on_the_floor(tmp_path: Path) -> None:
    """Control: without it, a permanently broken harness reads as a working gate."""
    floor, report = _coverage_gate()
    _write_gate_project(tmp_path, report, covered=round(10 * floor))

    result = _run_gate_project(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Coverage failure" not in result.stdout
    # Acceptance criterion 3, and a different code path from the line above.
    # pytest-cov decides the exit status on the rounded total and the banner on
    # the unrounded one, so a run can exit 0 while still printing FAIL -- that
    # disagreement is the reported defect, and at 89.996% it still reproduces.
    # Asserting only the absence of the failure-path diagnostic would pass there.
    assert "FAIL" not in result.stdout, result.stdout


def test_ci_omits_verification_report_and_keeps_read_only_maintenance() -> None:
    """ADR 0212 removes clock-driven reporting, retaining least-privilege maintenance."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()

    assert "verification-report" not in workflow
    assert "--fail-on-stale" not in workflow
    assert re.search(r"schedule:\n\s+- cron: '[^']+'", workflow)
    permissions = re.search(
        r"^permissions:\n(?P<body>(?:  .+\n)+)\n", workflow, re.MULTILINE
    )
    assert permissions
    assert permissions["body"] == "  contents: read\n"
    job = re.search(
        r"\n  python-support-drift:\n(?P<body>(?:(?:    .*)?\n)+)", workflow
    )
    assert job
    assert "permissions:" not in job["body"]


# Each route measures about 0.6 s on an idle host (probes plus one real prek run);
# the bound only has to tell a hang from load, so it stays far above that.
VERIFICATION_ROUTE_TIMEOUT_SECONDS = 30

RUNTIME_GATES = {"test", "smoke", "build", "verify-artifacts", "cli-root", "cli-groups"}


@pytest.fixture
def verification_route(tmp_path: Path):
    """Keep real orchestration; replace expensive command boundaries with probes."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        textwrap.dedent(
            f"""\
            import os
            from pathlib import Path
            import sys

            args = sys.argv[1:]
            if args[:3] == ["run", "--no-sync", "prek"]:
                executable = {str(Path(sys.executable).parent / "prek")!r}
                os.execv(executable, [executable, *args[3:]])
            cli = {{
                ("run", "--no-sync", "hmcpctl", "--help"): "cli-root",
                ("run", "--no-sync", "python", "scripts/smoke_cli_groups.py"): "cli-groups",
            }}
            gate = args[0] if len(args) == 1 else cli[tuple(args)]
            with Path("trace").open("a") as trace:
                trace.write(gate + "\\n")
            if gate == os.environ.get("FAIL_GATE"):
                print("deliberate gate failure: " + gate, file=sys.stderr)
                sys.exit(37)
            """
        )
    )
    leaves = (
        STATIC_GATES
        | (RUNTIME_GATES - {"cli-root", "cli-groups"})
        | {"test-group", "test-collected"}
    )
    lines = []
    recipe = ""
    emitted = False
    for line in (ROOT / "justfile").read_text().splitlines():
        header = re.match(r"^([a-z][a-z-]*)(?: [^:]*)?:", line)
        if header:
            recipe, emitted = header[1], False
        if line.startswith("    ") and recipe in leaves:
            if not emitted:
                gate = "test" if recipe == "test-collected" else recipe
                lines.append(f"    {shlex.quote(sys.executable)} probe.py {gate}")
                emitted = True
        else:
            lines.append(line)
    (tmp_path / "justfile").write_text("\n".join(lines) + "\n")
    shutil.copy2(ROOT / ".pre-commit-config.yaml", tmp_path)
    uv = tmp_path / "uv"
    uv.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(probe))} "$@"\n'
    )
    uv.chmod(0o755)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)

    def run(route: str, failure: str = "", workflow: str | None = None):
        if workflow is None:
            workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        names = (
            "Run static gates through hooks",
            "Run test group",
            "Run runtime verification suite",
        )
        steps = [
            step
            for job in ("static", "test-groups", "ci")
            for step in re.finditer(
                r"^      - name: (?P<name>[^\n]+)\n(?P<body>.*?)"
                r"(?=^      - |\Z)",
                _job_body(workflow, job),
                re.MULTILINE | re.DOTALL,
            )
        ]
        for name in names:
            assert sum(step["name"] == name for step in steps) == 1, name
        hosted = []
        for step in steps:
            if step["name"] not in names:
                continue
            commands = re.findall(r"^        run: (.+)$", step["body"], re.MULTILINE)
            assert len(commands) == 1 and not commands[0].startswith(("|", ">"))
            command = commands[0].replace('"$TEST_PYTHON"', "3.12")
            if step["name"] == "Run test group":
                hosted.extend(
                    command.replace('"$TEST_GROUP"', group)
                    for group in (
                        "domain-and-unit",
                        "application",
                        "procedure-arms",
                        "tooling",
                    )
                )
            else:
                hosted.append(command)
        command = "just verify" if route == "local" else "\n".join(hosted)
        try:
            result = subprocess.run(
                ["bash", "-e", "-c", command],
                cwd=tmp_path,
                env={
                    **os.environ,
                    "PATH": f"{tmp_path}:{os.environ['PATH']}",
                    "FAIL_GATE": failure,
                    # A private prek store keeps a concurrent run in another
                    # worktree from holding the shared store lock under this test.
                    "PREK_HOME": str(tmp_path / "prek-home"),
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=VERIFICATION_ROUTE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as expired:
            pytest.fail(
                f"{route} verification route exceeded "
                f"{VERIFICATION_ROUTE_TIMEOUT_SECONDS} s (about 0.6 s measured on an "
                "idle host): most likely host load or a lock, since a gate failure exits "
                "rather than hangs; a hung gate also lands here. "
                f"Partial output: {expired.stdout!r} {expired.stderr!r}"
            )
        return result, (tmp_path / "trace").read_text().splitlines()

    return run


@pytest.mark.parametrize("route", ["local", "hosted"])
def test_verification_routes_execute_gates_once(verification_route, route: str) -> None:
    result, trace = verification_route(route)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(trace) == sorted(
        [
            *STATIC_GATES,
            *RUNTIME_GATES,
            *(["test-group"] * 4 if route == "hosted" else []),
        ]
    )
    assert trace.index("build") < trace.index("verify-artifacts")
    assert trace.index("test") < trace.index("smoke")
    assert trace.index("test") < trace.index("build")


def test_verification_route_timeout_is_reported_apart_from_a_gate_failure(
    verification_route, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)

    with pytest.raises(pytest.fail.Exception, match="host load or a lock"):
        verification_route("hosted")


@pytest.mark.parametrize("route", ["local", "hosted"])
@pytest.mark.parametrize("failure", sorted(STATIC_GATES | RUNTIME_GATES))
def test_verification_routes_propagate_gate_failure(
    verification_route, route: str, failure: str
) -> None:
    result, trace = verification_route(route, failure)
    assert result.returncode != 0, result.stdout + result.stderr
    assert failure in trace
    assert f"deliberate gate failure: {failure}" in result.stdout + result.stderr
    if failure in STATIC_GATES:
        assert not (set(trace) & (RUNTIME_GATES | {"test-group"}))
    else:
        assert trace[-1] == failure
        if failure == "test":
            assert not (set(trace) & (RUNTIME_GATES - {"test"}))


def test_hosted_verification_ignores_multiline_preparation(verification_route) -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    preparation = """      - name: Prepare observation
        run: |
          printf 'preparation is not a verification gate\\n'
"""
    workflow = workflow.replace(
        "      - name: Run runtime verification suite\n",
        preparation + "      - name: Run runtime verification suite\n",
        1,
    )

    result, trace = verification_route("hosted", workflow=workflow)

    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(trace) == sorted(
        [*STATIC_GATES, *RUNTIME_GATES, *(["test-group"] * 4)]
    )
    assert trace.index("scenario-gap") < trace.index("test")
    assert trace.index("build") < trace.index("verify-artifacts")


@pytest.mark.parametrize(
    "step_name,command",
    [
        (
            "Run static gates through hooks",
            "UV_NO_SYNC=1 uv run --no-sync prek run --all-files",
        ),
        ("Run runtime verification suite", "just verify-runtime"),
    ],
)
@pytest.mark.parametrize("copies", [0, 2])
def test_hosted_verification_rejects_missing_or_duplicate_steps(
    verification_route, step_name: str, command: str, copies: int
) -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    if command == "just verify-runtime":
        command = 'just verify-collected "$TEST_PYTHON"'
    step = f"      - name: {step_name}\n        run: {command}\n"
    assert workflow.count(step) == 1
    workflow = workflow.replace(step, step * copies)

    with pytest.raises(AssertionError, match=step_name):
        verification_route("hosted", workflow=workflow)


def test_hosted_verification_preserves_workflow_order(verification_route) -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    static = (
        "      - name: Run static gates through hooks\n"
        "        run: UV_NO_SYNC=1 uv run --no-sync prek run --all-files\n"
    )
    runtime = '      - name: Run runtime verification suite\n        run: just verify-collected "$TEST_PYTHON"\n'
    assert workflow.count(static) == workflow.count(runtime) == 1
    workflow = workflow.replace(static, "GATE_PLACEHOLDER\n").replace(runtime, static)
    workflow = workflow.replace("GATE_PLACEHOLDER\n", runtime)

    result, trace = verification_route("hosted", workflow=workflow)

    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(trace) == sorted(
        [*STATIC_GATES, *RUNTIME_GATES, *(["test-group"] * 4)]
    )
    assert trace.index("cli-groups") < trace.index("lint")
    assert trace.index("build") < trace.index("verify-artifacts")


def test_distributed_test_groups_keep_complete_native_producers() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    static = _job_body(workflow, "static")
    groups = _job_body(workflow, "test-groups")
    final = _job_body(workflow, "ci")
    assert "UV_NO_SYNC=1 uv run --no-sync prek run --all-files" in static
    # ADR 0383: producers start with the hooks; the aggregator alone joins them.
    assert "needs:" not in static and "needs:" not in groups
    assert "max-parallel: 20" in groups and "fail-fast: false" in groups
    axes = {
        name: shlex.split(values.replace(",", " "))
        for name, values in re.findall(
            r"^        ([a-z-]+): \[([^\n]+)\]$",
            groups,
            re.MULTILINE,
        )
    }
    assert axes == {
        "architecture": ["amd64"],
        "runner": ["ubuntu-24.04"],
        "python-version": SUPPORTED_PYTHONS,
        "group": ["domain-and-unit", "application", "procedure-arms", "tooling"],
    }
    assert "TEST_GROUP: ${{ matrix.group }}" in groups
    assert "TEST_PYTHON: ${{ matrix.python-version }}" in final
    assert 'run: just test-group "$TEST_GROUP"' in groups
    assert "include-hidden-files: true" in groups
    assert "path: |\n            .coverage\n            dist/test-results.xml" in groups
    assert "needs: [static, test-groups]" in final
    assert "if: always()" in final
    assert "merge-multiple: false" in final
    assert 'run: just verify-collected "$TEST_PYTHON"' in final
    assert (
        "pattern: test-coverage-${{ matrix.architecture }}-py${{ matrix.python-version }}-*"
        in final
    )
    assert "run-id:" not in final and "github-token:" not in final
    assert final.index("Require successful test producers") < final.index(
        "Check out repository"
    )
    assert final.index("Run runtime verification suite") < final.index(
        "Retain validated wheel"
    )
    for body in (static, groups, final):
        assert "continue-on-error" not in body
        assert "timeout-minutes: 30" in body
        assert "fetch-depth: 0" in body


def test_aggregator_guard_reads_both_producers_unconditionally() -> None:
    """ADR 0383: this guard is the only thing between a failed hook and a green verify."""
    body = _job_body((ROOT / ".github/workflows/ci.yml").read_text(), "ci")
    assert "    needs: [static, test-groups]\n    if: always()\n" in body
    steps = body[body.index("    steps:\n") :]
    assert steps.startswith(
        "    steps:\n      - name: Require successful test producers\n"
    )
    guard = re.match(
        r"    steps:\n(?P<step>      - name: [^\n]*\n.*?)(?=      - name: )",
        steps,
        re.DOTALL,
    )
    assert guard
    step = guard["step"]
    assert "          STATIC_GATE_RESULT: ${{ needs.static.result }}\n" in step
    assert "          GROUP_TEST_RESULT: ${{ needs.test-groups.result }}\n" in step
    assert step.count("_RESULT: ") == 2
    assert not re.search(r"^\s+(?:if|continue-on-error):", step, re.MULTILINE)


@pytest.mark.parametrize(
    "static_result,test_result",
    [
        ("success", "success"),
        ("failure", "success"),
        ("skipped", "success"),
        ("cancelled", "success"),
        ("success", "failure"),
        ("success", "skipped"),
        ("success", "cancelled"),
        ("success", ""),
        ("", "success"),
        ("failure", "failure"),
        ("", ""),
    ],
)
def test_distributed_dependency_guard_fails_closed(static_result, test_result):
    body = _job_body((ROOT / ".github/workflows/ci.yml").read_text(), "ci")
    guard = re.search(
        r"name: Require successful test producers\n.*?run: \|\n(?P<code>(?:          [^\n]*\n)+)",
        body,
        re.DOTALL,
    )
    assert guard
    command = textwrap.dedent(guard["code"])
    result = subprocess.run(
        ["bash", "-e", "-c", command],
        env={
            **os.environ,
            "STATIC_GATE_RESULT": static_result,
            "GROUP_TEST_RESULT": test_result,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode == 0) is (static_result == test_result == "success")
