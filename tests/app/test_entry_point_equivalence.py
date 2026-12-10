"""`hmcpctl` and `python -m hmcpctl` are one program.

ADR 0128 holds the two invocations equivalent "by construction, not by a standing
test", and moved L5 -- the live suite's only fd-2-closed launch -- onto the module
form on that premise. This module is that standing test: if the two ever stop being
one program, L5 keeps passing while proving its property about a program no operator
runs.

The app-installed subprocess checks cover two distinct regressions:

* the command tree, which catches a divergence in what the two forms dispatch to;
* the exit status, which catches a divergence in how that program's status is
  signalled -- ADR 0128's named risk, `hmcpctl.main` returning a status instead of
  raising while `__main__.py` no longer wraps it.

Between them the arms observe rendered help, stderr during that render, and an exit
code, and nothing else -- so logic added to `__main__.py` that changes only import
order, `sys.path`, logging configuration, or the child environment passes unseen. What
covers that is exclusion (a) and review, not this module: observing it from a CLI
subprocess needs an instrumented launch surface costing more than the risk it removes.

Measured on this branch, that named regression needs *both* halves. A bare `main()`
in `__main__.py` alone does not diverge, because `app()` runs in Click's standalone
mode and raises `SystemExit` itself; with `main` also returning a status, the console
script's `sys.exit(main())` reports it (3) while a bare `main()` reports none (0).

ADR 0128:117-125 records two ways the invocations are intended *not* to be identical,
and both are accommodated rather than asserted:

* the Typer/Click program name, which appears in every `Usage:` line. It is taken as
  an opaque string -- the differing middle between the two `Usage:` lines' shared
  prefix and shared tail -- and replaced with one placeholder in that line only.
  Deriving it instead (from `sys.executable` plus the module name, say) would
  reproduce Click's own `_detect_program_name` and break on a Click upgrade for a
  reason that has nothing to do with `hmcpctl`. Confining the substitution to the
  `Usage:` line matters: `hmcpctl` recurs inside `--profile`'s help text, where
  `python -m hmcpctl` does not, so a whole-output substitution corrupts the console
  form alone and is red at HEAD.
* `sys.path[0]`, which `-m` sets to the working directory. Both forms are launched
  with `cwd` at an empty `tmp_path` rather than under `-P`, so the module form keeps
  the `sys.path[0]` entry an operator's launch has while pointing it at a directory
  that shadows nothing. Neither compared observation reads `sys.path[0]`; whether `-P`
  closes the shadowing exposure ADR 0128:120-133 records is issue #725.

The child environment is pinned rather than inherited, because Click sizes help text
from the terminal. `COLUMNS` is wide enough that the longer program name's `Usage:`
line does not wrap; a narrower *equal* width is not sufficient, because the two names
differ in length and no single-line substitution reconciles a differing line count.

Styling is stripped rather than suppressed. rich decides it is writing to a terminal
from any of `TTY_COMPATIBLE`, `FORCE_COLOR`, `PY_COLORS` or -- via Typer -- `GITHUB_ACTIONS`,
which is set on every CI leg; and `NO_COLOR` then removes the colour but not the other
SGR attributes. A styled `Usage:` line matches no prefix and splits the module form's
program name into escape-delimited runs, so both normalisation steps fail at once.
Chasing that key list would mean tracking rich's own precedence, so the escapes come
out of the captured text instead and any future key is covered by construction.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from importlib.abc import MetaPathFinder
from pathlib import Path
from types import SimpleNamespace

import pytest

from hmcpctl import main

REPO_ROOT = Path(__file__).parents[2]

_PLACEHOLDER = "<prog>"

# Removed from the child environment: `HMC_*` selects a connection, the config-dir keys
# move where a profile is read from, the colour keys make rich style what it renders,
# and Typer reads `TERMINAL_WIDTH` in preference to the `COLUMNS` pinned below -- a
# narrow inherited value would wrap the longer program name's `Usage:` line alone.
_DROPPED = (
    "XDG_CONFIG_HOME",
    "APPDATA",
    "FORCE_COLOR",
    "CLICOLOR_FORCE",
    "TERMINAL_WIDTH",
)

# SGR escapes, which survive `NO_COLOR`. The sibling idiom at
# `tests/app/test_fail_closed_startup.py:94-96`.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _launchers() -> tuple[list[str], list[str]]:
    """The two forms, both pinned to this checkout's virtualenv.

    The console-script half is `test_fail_closed_startup.py`'s: a proof that silently
    ran against another build is worse than no proof. The module half needs the same
    pin, which `sys.executable` gives only while it is the interpreter beside that
    script -- so the two are required to share a `bin` directory.
    """
    executable = shutil.which("hmcpctl")
    if executable is None:
        pytest.skip("the hmcpctl console script is not on PATH")
    assert str(REPO_ROOT) in str(Path(executable).resolve().parents[1]), (
        "the console script resolves outside this checkout, so the equivalence proved "
        "would belong to a different build of hmcpctl"
    )
    # The parent directories are resolved, not the interpreter: a venv's `bin/python`
    # is a symlink out to the interpreter it was created from, so resolving *it* would
    # leave the venv, while resolving its directory stays inside and makes one venv
    # reached by two spellings compare equal.
    assert Path(sys.executable).parent.resolve() == Path(executable).parent.resolve(), (
        f"{sys.executable} is not beside {executable}, so the two forms would compare "
        "two different installs rather than two entry points into one"
    )
    return [executable], [sys.executable, "-m", "hmcpctl"]


def _child_env(home: Path) -> dict[str, str]:
    env = {
        name: value for name, value in os.environ.items() if not name.startswith("HMC_")
    }
    for name in _DROPPED:
        env.pop(name, None)
    env["HOME"] = str(home)
    env["NO_COLOR"] = "1"
    env["COLUMNS"] = "100"
    env["LINES"] = "50"
    return env


Completed = subprocess.CompletedProcess[str]


def _run_both(args: list[str], tmp_path: Path) -> tuple[Completed, Completed]:
    """Run one argument list under both forms, from one environment."""
    console, module = _launchers()
    env = _child_env(tmp_path)

    def run(launcher: list[str]) -> Completed:
        return subprocess.run(
            [*launcher, *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )

    return run(console), run(module)


def _plain_lines(text: str) -> list[str]:
    """Unstyle, then rstrip: rich pads every line out to the terminal width.

    In that order, because a forced-terminal render puts the padding *inside* the
    styling and closes with a reset, so the spaces are not trailing until the escapes
    are gone.
    """
    return [_ANSI.sub("", line).rstrip() for line in text.splitlines()]


def _usage_line(lines: list[str], form: str) -> str:
    usage = [line for line in lines if line.lstrip().startswith("Usage:")]
    assert len(usage) == 1, (
        f"expected exactly one Usage: line from the {form}, got {len(usage)}; the run "
        "did not render the help it was asked for"
    )
    return usage[0]


def _common_suffix(left: str, right: str) -> str:
    return os.path.commonprefix([left[::-1], right[::-1]])[::-1]


def _normalise(
    console_lines: list[str], module_lines: list[str], command_path: tuple[str, ...]
) -> tuple[str, str]:
    """Replace each form's program name with one placeholder, in its `Usage:` line."""
    console_usage = _usage_line(console_lines, "console script")
    module_usage = _usage_line(module_lines, "module form")
    if console_usage == module_usage:
        return "\n".join(console_lines), "\n".join(module_lines)

    prefix = os.path.commonprefix([console_usage, module_usage])
    tail = _common_suffix(console_usage, module_usage)
    # Without this, a divergence in the command *path* would sit in the differing
    # middle and be normalised away along with the program name. Whole tokens, not
    # substrings: a `systems` renamed to `legacysystems` is a suffix of itself.
    # What it bounds is that the command path survived, not that the substituted
    # middle held the program name and nothing else.
    for token in (*command_path, "[OPTIONS]"):
        assert token in tail.split(), (
            f"{token!r} is not a whole token in the two Usage lines' shared tail "
            f"{tail!r}: either the command trees diverged rather than only the program "
            "name, or the Usage line wrapped at the pinned width"
        )

    replaced = prefix + _PLACEHOLDER + tail
    return (
        "\n".join(
            replaced if line == console_usage else line for line in console_lines
        ),
        "\n".join(replaced if line == module_usage else line for line in module_lines),
    )


@pytest.mark.parametrize("command_path", [(), ("systems",)], ids=["root", "systems"])
def test_both_forms_render_the_same_command_tree(tmp_path, command_path):
    """`--help` for the root and one representative subcommand, program name aside."""
    console, module = _run_both([*command_path, "--help"], tmp_path)

    for form, result in (("console script", console), ("module form", module)):
        assert result.returncode == 0, (
            f"the {form} exited {result.returncode} rather than rendering help: "
            f"{result.stderr}"
        )
    # Rendering help writes nothing to stderr under either form, so anything one of
    # them emits there is logic the other does not have -- a warning filter, a logging
    # handler, or a banner added to `__main__.py`, which no stdout comparison sees.
    assert console.stderr == module.stderr == "", (
        f"rendering help wrote to stderr: console {console.stderr!r}, module "
        f"{module.stderr!r}"
    )

    normalised_console, normalised_module = _normalise(
        _plain_lines(console.stdout), _plain_lines(module.stdout), command_path
    )
    assert normalised_console == normalised_module, (
        "the console script and python -m hmcpctl render different command trees; "
        "only the program name is an intended difference (ADR 0128:117-119)"
    )


@pytest.mark.parametrize(
    "args",
    [["definitely-not-a-command"], ["serve"]],
    ids=["unknown-subcommand", "missing-required-option"],
)
def test_both_forms_reject_a_bad_argument_with_the_same_status(tmp_path, args):
    """One usage error raised by the parser, one raised inside the command body.

    The second is the arm that would move first if `hmcpctl.main` started returning a
    status: it is raised by `serve` itself rather than by Click's parser.
    """
    console, module = _run_both(args, tmp_path)

    assert console.returncode == module.returncode, (
        f"the console script exited {console.returncode} and python -m hmcpctl exited "
        f"{module.returncode} on `{' '.join(args)}`; the two entry points no longer "
        "signal the same exit status (ADR 0128:111-114)"
    )
    assert console.returncode == 2, (
        f"expected a usage error (2) from `{' '.join(args)}`, got "
        f"{console.returncode}; both forms agreeing on some other status would not "
        "prove they reached the program"
    )


def _fail_cli_import(monkeypatch, name):
    missing = ModuleNotFoundError(name=name)

    class MissingCLIImport(MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "hmcpctl.cli":
                raise missing

    monkeypatch.delitem(sys.modules, "hmcpctl.cli", raising=False)
    monkeypatch.setattr(sys, "meta_path", [MissingCLIImport(), *sys.meta_path])
    return missing


@pytest.mark.parametrize(
    "name", ["typer", "rich", "fastmcp", "mcp", "mcp_types", "uvicorn"]
)
def test_main_exits_with_install_hint_for_missing_app_import(monkeypatch, capsys, name):
    _fail_cli_import(monkeypatch, name)
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.splitlines() == [
        'The CLI requires the app extra. Run pip install "hmcpctl[app]"'
    ]


@pytest.mark.parametrize("name", [None, "hmcpctl.cli", "unrelated", "typer.internal"])
def test_main_reraises_unrelated_missing_import(monkeypatch, name):
    missing = _fail_cli_import(monkeypatch, name)
    with pytest.raises(ModuleNotFoundError) as raised:
        main()
    assert raised.value is missing


def test_main_reraises_missing_module_from_app_execution(monkeypatch):
    missing = ModuleNotFoundError(name="typer")

    def fail_app():
        raise missing

    monkeypatch.setitem(sys.modules, "hmcpctl.cli", SimpleNamespace(app=fail_app))
    with pytest.raises(ModuleNotFoundError) as raised:
        main()
    assert raised.value is missing
