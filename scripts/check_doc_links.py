"""Check tracked Markdown with offline Lychee and enforce Git target membership."""

from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import SplitResult, unquote_to_bytes, urlsplit

_REPO_ROOT = Path(__file__).resolve().parents[1]
_QUERY_TIMEOUT_SECONDS = 60


class DocLinksError(Exception):
    """The checker could not inspect the repository."""


def _tracked(root: Path) -> list[str]:
    """Tracked paths in *root*, read with inherited Git routing removed."""
    command = ["git", "ls-files", "-z"]
    try:
        # A fixed, read-only Git inventory query.
        result = subprocess.run(  # nosec B603 B607
            command,
            cwd=root,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            capture_output=True,
            timeout=_QUERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DocLinksError(
            f"could not run `git ls-files -z` in {root}: {error}"
        ) from error
    if result.returncode != 0:
        reason = " ".join(os.fsdecode(result.stderr).split())
        raise DocLinksError(f"`git ls-files -z` failed in {root}: {reason}")
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def _printable(value: str) -> str:
    """Keep filenames readable and each diagnostic on one physical line."""
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in value)


def _lychee(cwd: Path, args: list[str], stdin: str = "") -> dict:
    command = [
        str(Path(sys.executable).with_name("lychee")),
        "--config",
        os.devnull,
        "--offline",
        "--scheme",
        "file",
        "--verbose",
        "--format",
        "json",
        "--no-progress",
        *args,
    ]
    try:
        result = subprocess.run(  # nosec B603
            command,
            cwd=cwd,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            timeout=_QUERY_TIMEOUT_SECONDS,
            env={k: v for k, v in os.environ.items() if not k.startswith("LYCHEE_")},
        )
        if result.returncode not in (0, 2):
            raise DocLinksError(f"Lychee failed: {result.stderr.strip()}")
        report = json.loads(result.stdout)
        if result.returncode and not report["error_map"]:
            raise DocLinksError("Lychee failed without per-file diagnostics")
        return report
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise DocLinksError(f"could not run Lychee; run `just setup`: {exc}") from exc


def _fragment_errors(cwd: Path, fragments: dict[str, list[str]]) -> list[str]:
    if not fragments:
        return []
    # Only tracked Markdown targets reach Lychee's file reader. Native autolinks
    # retain the same URI/fragment without interpreting the original Markdown again.
    urls = list(fragments)
    report = _lychee(
        cwd,
        ["--include-fragments", "--default-extension", "md", "--", "-"],
        "".join(f"<{url}>\n" for url in urls),
    )
    errors = report["error_map"].get("stdin", [])
    if report["successful"] + len(errors) != len(urls):
        raise DocLinksError("Lychee did not check every tracked Markdown fragment")
    return [
        diagnostic
        for entry in errors
        for diagnostic in fragments[urls[entry["span"]["line"] - 1]]
    ]


def _local_links(
    root: Path, cwd: Path, documents: list[Path], problems: list[str]
) -> Iterator[tuple[Path, int, SplitResult]]:
    for start in range(0, len(documents), 100):
        batch = documents[start : start + 100]
        # Exclude before opening any target. Verbose JSON still contains
        # each extracted URI and its source span, including repeated links.
        report = _lychee(
            cwd,
            [
                "--exclude",
                ".*",
                "--root-dir",
                str(root),
                "--hidden",
                "--no-ignore",
                "--",
                *(glob.escape(str(p)) for p in batch),
            ],
        )
        for source, entries in report["error_map"].items():
            page = Path(source).relative_to(root)
            for entry in entries:
                problems.append(
                    f"{page}:{entry['span']['line']}: invalid link destination"
                )
        if report["excludes"] + report["errors"] != report["total"]:
            raise DocLinksError("Lychee could not extract all document links")
        for source, entries in report["excluded_map"].items():
            page = Path(source)
            if page not in batch:
                raise DocLinksError(f"Lychee inspected an unexpected source: {page}")
            for entry in entries:
                url = urlsplit(entry["url"])
                if url.scheme != "file" or url.netloc:
                    continue
                yield page, entry["span"]["line"], url


def _scan(root: Path) -> tuple[list[str], int, int]:
    root = root.resolve()
    tracked = {root / name for name in _tracked(root)}
    files = {p for p in tracked if p.is_file() and p.resolve() in tracked}
    documents = sorted(path for path in files if path.suffix == ".md")
    if not documents:
        raise DocLinksError(f"no tracked Markdown file found in {root}")
    for path in documents:
        try:
            str(path).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise DocLinksError(
                f"rename non-UTF-8 Markdown path {path.relative_to(root)}"
            ) from exc
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise DocLinksError(
                f"{path.relative_to(root)} is not UTF-8: {exc.reason}"
            ) from exc
        except OSError as exc:
            raise DocLinksError(
                f"could not read {path.relative_to(root)}: {exc.strerror}"
            ) from exc
    targets = files | {
        root / parent for path in files for parent in path.relative_to(root).parents
    }
    problems: list[str] = []
    fragments: dict[str, list[str]] = {}
    checked = 0
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        for page, line, url in _local_links(root, cwd, documents, problems):
            checked += 1
            target = Path(os.path.normpath(os.fsdecode(unquote_to_bytes(url.path))))
            name = os.path.relpath(target, page.parent)
            if url.query:
                name += "?" + url.query
            if url.fragment:
                name = (
                    ("" if target == page and not url.query else name)
                    + "#"
                    + url.fragment
                )
            location = f"{page.relative_to(root)}:{line}"
            if target not in targets:
                problems.append(f"{location}: missing: {name}")
            elif url.fragment and target in files and target.suffix == ".md":
                uri = target.as_uri() + "#" + url.fragment
                fragments.setdefault(uri, []).append(f"{location}: anchor: {name}")
        problems.extend(_fragment_errors(cwd, fragments))
    return sorted(problems), checked, len(documents)


def check(root: Path) -> list[str]:
    return _scan(root)[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_REPO_ROOT,
        help=f"repository to check (default: {_REPO_ROOT})",
    )
    root: Path = parser.parse_args(argv).repo_root.resolve()
    try:
        problems, checked, documents = _scan(root)
    except DocLinksError as error:
        print(f"ERROR: {_printable(str(error))}", file=sys.stderr)
        return 1
    for problem in problems:
        print(_printable(problem), file=sys.stderr)
    if problems:
        return 1
    print(f"OK: {checked} relative link(s) in {documents} Markdown file(s) resolve.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
