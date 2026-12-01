"""Guard: every relative link in a tracked Markdown file resolves, fragment included.

A relative link must name a tracked file or a directory holding one. When it carries a
``#fragment`` and names a tracked Markdown file, the fragment must be one of the
anchors GitHub renders for that file: an ATX heading slugged the GitHub way (with
``-1``, ``-2``, ... on repeats) or the ``id``/``name`` of an ``<a>`` tag.

The tree is ``git ls-files``, not the directory listing, so an untracked file --
including a local-only reference corpus linked into a worktree -- is neither read nor
a valid target, and a tracked file deleted from the work tree is reported missing.

Skipped by design: targets with a URI scheme or starting with ``//`` (external),
links inside fenced or indented code blocks and inline code spans, fragments on non-Markdown
targets, setext headings, and HTML ``href``/``src`` attributes.

Usage:
    python scripts/check_doc_links.py [--repo-root <path>]
"""

from __future__ import annotations

import argparse
import bisect
import os
import posixpath
import re
import subprocess  # nosec B404
import sys
from collections import Counter
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

from markdown_it import MarkdownIt
from markdown_it.parser_inline import RuleFuncInlineType
from markdown_it.rules_inline import StateInline, backtick, html_inline, image, link
from markdown_it.token import Token
from markdown_it.utils import EnvType

_REPO_ROOT = Path(__file__).resolve().parent.parent
_QUERY_TIMEOUT_SECONDS = 60

_BLOCKS = MarkdownIt("commonmark").disable(["inline", "text_join"])
_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_CODE_SPAN = re.compile(
    r"(?<!`)(`+)(?!`)((?:(?!\n[ \t]*\n).)+?)(?<!`)\1(?!`)", re.DOTALL
)
_LINK = re.compile(
    r"!?\[((?:[^\[\]]|\[[^\[\]]*\])*)\]"
    r"\(\s*(<[^>\n]*>|[^\s()]*(?:\([^\s()]*\)[^\s()]*)*)"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)
_REFERENCE = re.compile(
    r"^ {0,3}\[(?!\^)[^\]\n]+\]:[ \t]*(<[^>\n]*>|\S+)", re.MULTILINE
)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_ATX = re.compile(
    r"^(?:[ \t]*(?:>|[-*+]|\d+[.)])[ \t]*)* {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$"
)
_HTML_ANCHOR = re.compile(
    r"<a\s[^>]*\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE
)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class DocLinksError(Exception):
    """The guard could not read its inputs."""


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
            text=True,
            errors="replace",
            timeout=_QUERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DocLinksError(
            f"could not run `git ls-files -z` in {root}: {error}"
        ) from error
    if result.returncode != 0:
        reason = " ".join(result.stderr.split())
        raise DocLinksError(f"`git ls-files -z` failed in {root}: {reason}")
    return [path for path in result.stdout.split("\0") if path]


def _blank(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group(0))


def _without_fenced_code(
    lines: list[str], raw: Collection[int] = ()
) -> tuple[list[str], set[int]]:
    """Mask legacy fences and identify continuations of fences opened inside raw HTML."""
    lines = lines.copy()
    fence = ""
    start = 0
    raw_fences: set[int] = set()
    for index, line in enumerate(lines):
        match = _FENCE.match(line)
        if not fence:
            if not match:
                continue
            fence = match.group(1)
            start = index
        elif (
            match
            and match.group(1)[0] == fence[0]
            and len(match.group(1)) >= len(fence)
            and not match.group(2).strip()
        ):
            fence = ""
        if start in raw:
            raw_fences.add(index)
        lines[index] = ""
    return lines, raw_fences


def _legacy_prose(text: str) -> str:
    lines, _ = _without_fenced_code(text.split("\n"))
    return _HTML_COMMENT.sub(_blank, "\n".join(lines))


def _titled_destination(
    state: StateInline, start: int, emitted: list[Token]
) -> str | None:
    """Keep a rendered direct link's original destination spelling for diagnostics."""
    opening = next(
        (token for token in emitted if token.type in {"link_open", "image"}), None
    )
    if (
        opening is None
        or "title" not in opening.attrs
        or state.src[state.pos - 1] != ")"
    ):
        return None
    bracket = start + (opening.type == "image")
    label_end = state.md.helpers.parseLinkLabel(state, bracket)
    if state.src[label_end + 1 : label_end + 2] != "(":
        return None
    pos = label_end + 2
    while state.src[pos] in " \t\n":
        pos += 1
    destination = state.md.helpers.parseLinkDestination(state.src, pos, state.pos)
    return state.src[pos : destination.pos]


def _record_source_range(rule: RuleFuncInlineType) -> RuleFuncInlineType:
    """Attach input offsets to tokens while leaving CommonMark's rule order intact."""

    def located(state: StateInline, silent: bool) -> bool:
        start = state.pos
        previous = len(state.tokens)
        matched = rule(state, silent)
        if matched and not silent and len(state.tokens) > previous:
            token = state.tokens[-1]
            token.meta["source_range"] = (start, state.pos)
            if rule in (link, image):
                token.meta["titled_target"] = _titled_destination(
                    state, start, state.tokens[previous:]
                )
        return matched

    return located


for _name, _rule in (
    ("backticks", backtick),
    ("html_inline", html_inline),
    ("image", image),
    ("link", link),
):
    _BLOCKS.inline.ruler.at(_name, _record_source_range(_rule))


def _inline_masks(
    tokens: list[Token], offset: int = 0
) -> Iterator[tuple[int, int, bool, str | None]]:
    for token in tokens:
        if "source_range" not in token.meta:
            continue
        start, end = token.meta["source_range"]
        if (target := token.meta.get("titled_target")) is not None:
            yield offset + start, offset + end, False, target
        elif token.type == "image":
            # Image children are tokenized from the label substring following '!['.
            for first, last, comment, _ in _inline_masks(
                token.children or [], offset + start + 2
            ):
                yield first, last, comment, None
        elif token.type == "code_inline" or token.content.startswith("<!--"):
            yield offset + start, offset + end, token.type == "html_inline", None


def _delimiter_offsets(block: str, content: str, positions: set[int]) -> dict[int, int]:
    """Map retained delimiters to source columns after list or quote prefixes."""
    raw_lines = block.split("\n")
    parsed_lines = content.split("\n")
    raw_starts = [0, *(m.end() for m in re.finditer("\n", block))]
    starts = [0, *(m.end() for m in re.finditer("\n", content))]
    offsets = {}
    shifts: dict[tuple[int, str], int] = {}
    for pos in positions:
        line = bisect.bisect_right(starts, pos) - 1
        char = content[pos]
        # Container markers precede the content. ATX closing hashes never
        # contain a link, code or comment delimiter.
        key = line, char
        if key not in shifts:
            shifts[key] = raw_lines[line].rfind(char) - parsed_lines[line].rfind(char)
        offsets[pos] = raw_starts[line] + pos - starts[line] + shifts[key]
    return offsets


def _inline_views(
    block: str, content: str, environment: EnvType
) -> tuple[str, str, set[str], list[tuple[int, str]]]:
    """Mask actual code spans and comments, keeping code visible for heading slugs."""
    if (
        "`" not in content
        and "<!--" not in content
        and "](" not in content
        and not _HTML_ANCHOR.search(content)
    ):
        return block, block, set(), []
    prose = list(block)
    headings = prose.copy()
    tokens = _BLOCKS.inline.parse(content, _BLOCKS, environment, [])
    anchors = {
        anchor.group(1)
        for token in tokens
        if token.type == "html_inline" and (anchor := _HTML_ANCHOR.match(token.content))
    }
    masks = list(_inline_masks(tokens))
    if not masks:
        return block, block, anchors, []
    positions = {p for start, end, _, _ in masks for p in (start, end - 1)}
    offsets = _delimiter_offsets(block, content, positions) if block != content else {}
    targets = []
    line_breaks = [match.end() for match in re.finditer("\n", block)]
    for start, end, comment, target in masks:
        start, end = offsets.get(start, start), offsets.get(end - 1, end - 1) + 1
        if target is not None:
            targets.append((bisect.bisect_right(line_breaks, start), target))
        blank = re.sub(r"[^\n]", " ", block[start:end])
        prose[start:end] = blank
        if comment:
            headings[start:end] = blank
    return "".join(prose), "".join(headings), anchors, targets


def _block_lines(tokens: list[Token], source: str) -> tuple[set[int], set[int]]:
    """Return indented code lines and other blocks that cannot restore a live link."""
    limit = _BLOCKS.options.maxNesting
    code: set[int] = set()
    other: set[int] = set()
    for token in tokens:
        if token.map is None:
            continue
        start, end = token.map
        if (
            token.type in {"list_item_open", "blockquote_open"}
            and token.level + 1 >= limit
        ):
            raise DocLinksError(
                f"{source}:{start + 1}: Markdown nesting limit reached ({limit} token levels); "
                "reduce list or blockquote nesting so the document can be checked."
            )
        if token.type == "code_block":
            code.update(range(start, end))
        elif token.type == "fence" or (
            token.type == "html_block"
            and token.content.lstrip().startswith("<!--")
            and "-->" not in token.content
        ):
            other.update(range(start, end))
    return code, other


def _legacy_views(
    text: str, code: set[int], other: set[int]
) -> Iterator[tuple[int, str]]:
    yield 0, _legacy_prose(text)
    if code:
        lines = text.split("\n")
        start = 0
        for end in [*sorted(code | other), len(lines)]:
            if start < end:
                yield start, _legacy_prose("\n".join(lines[start:end]))
            start = end + 1


def _raw_excluded_lines(lines: list[str], tokens: list[Token]) -> set[int]:
    """Delegate legacy comments and fences originating in raw HTML to the existing checker."""
    raw = {
        index
        for token in tokens
        if token.type == "html_block" and token.map is not None
        for index in range(*token.map)
    }
    if not raw:
        return set()
    # Only original raw HTML can start a comment here. Keep all its possible
    # closing delimiters so the ordinary raw-HTML matcher owns the continuation.
    visible, raw_fences = _without_fenced_code(lines, raw)
    source = "\n".join(
        line if index in raw else line.replace("<!--", "    ")
        for index, line in enumerate(visible)
    )
    masked = _HTML_COMMENT.sub(_blank, source)
    return raw_fences | {
        index
        for index, (before, after) in enumerate(
            zip(source.split("\n"), masked.split("\n"), strict=True)
        )
        if before != after
    }


class _SourceView(NamedTuple):
    offset: int
    prose: str
    headings: str
    excluded: set[int]
    html_anchors: set[str]
    titled_targets: list[tuple[int, str]]


def _views(text: str, source: str) -> Iterator[_SourceView]:
    """Yield prose, heading source and source lines excluded from each view."""
    environment: EnvType = {}
    tokens = _BLOCKS.parse(text, environment)
    code, other = _block_lines(tokens, source)
    covered = code.copy()
    lines = text.split("\n")
    raw_excluded = _raw_excluded_lines(lines, tokens)
    for token in tokens:
        if token.type != "inline" or token.map is None:
            continue
        start, end = token.map
        if not raw_excluded.isdisjoint(range(start, end)):
            continue
        block = "\n".join(lines[start:end])
        prose, headings, html_anchors, titled_targets = _inline_views(
            block, token.content, environment
        )
        covered.update(range(start, end))
        yield _SourceView(start, prose, headings, set(), html_anchors, titled_targets)
    for offset, rendered in _legacy_views(text, code, other):
        prose = _CODE_SPAN.sub(_blank, rendered)
        html_anchors = {
            anchor
            for line, anchor in _located(prose, _HTML_ANCHOR, 1)
            if offset + line not in covered
        }
        yield _SourceView(offset, prose, rendered, covered, html_anchors, [])


def slugify(text: str) -> str:
    """The anchor GitHub renders for a heading whose source text is *text*."""
    text = _CODE_SPAN.sub(lambda match: match.group(2), text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return text.replace(" ", "-")


def anchors(text: str, source: str = "<input>") -> set[str]:
    """Every fragment a link may name in the Markdown document *text*."""
    html: set[str] = set()
    slugs: set[str] = set()
    seen: Counter[str] = Counter()
    headings: dict[int, str] = {}
    for view in _views(text, source):
        html.update(view.html_anchors)
        for index, line in enumerate(view.headings.split("\n"), start=view.offset):
            if index not in view.excluded and (heading := _ATX.match(line)):
                headings.setdefault(index, heading.group(1))
    for index in sorted(headings):
        base = slugify(headings[index])
        slug = base
        while slug in slugs:
            seen[base] += 1
            slug = f"{base}-{seen[base]}"
        slugs.add(slug)
    return html | slugs


def _located(
    prose: str, pattern: re.Pattern[str], group: int
) -> Iterator[tuple[int, str]]:
    starts = [match.end() for match in re.finditer("\n", prose)]
    for match in pattern.finditer(prose):
        if pattern is _LINK and _BLANK_LINE.search(match.group(1)):
            continue
        yield bisect.bisect_right(starts, match.start()), match.group(group)


def _targets(text: str, source: str) -> list[tuple[int, str]]:
    """``(line, target)`` for each link and reference definition outside code."""
    found: Counter[tuple[int, str]] = Counter()
    for view in _views(text, source):
        matches = [
            *view.titled_targets,
            *_located(view.prose, _LINK, 2),
            *_located(view.prose, _REFERENCE, 1),
        ]
        occurrences = Counter(
            (view.offset + line + 1, target)
            for line, target in matches
            if view.offset + line not in view.excluded
        )
        for key, count in occurrences.items():
            found[key] = max(found[key], count)
    return sorted(found.elements())


class _Tree:
    """The tracked files present in the work tree, and the directories holding them."""

    def __init__(self, root: Path, tracked: list[str]) -> None:
        self.root = root
        self.files = {path for path in tracked if (root / path).is_file()}
        self.dirs = {
            parent
            for path in self.files
            for parent in Path(path).parents
            if parent != Path(".")
        }
        self._anchors: dict[str, set[str]] = {}

    def read(self, path: str) -> str:
        try:
            return (self.root / path).read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise DocLinksError(f"{path} is not UTF-8: {error.reason}") from error
        except OSError as error:
            raise DocLinksError(f"could not read {path}: {error.strerror}") from error

    def exists(self, path: str) -> bool:
        return path == "." or path in self.files or Path(path) in self.dirs

    def anchors(self, path: str) -> set[str]:
        if path not in self._anchors:
            self._anchors[path] = anchors(self.read(path), path)
        return self._anchors[path]


def _problem(tree: _Tree, source: str, target: str) -> str | None:
    """``missing`` or ``anchor`` when *target*, linked from *source*, does not resolve."""
    link, _, fragment = target.removeprefix("<").removesuffix(">").partition("#")
    path = unquote(link.partition("?")[0])
    if not path:
        resolved = source
    elif path.startswith("/"):
        resolved = posixpath.normpath(path.lstrip("/"))
    else:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
    if not tree.exists(resolved):
        return "missing"
    in_markdown = resolved.endswith(".md") and resolved in tree.files
    if fragment and in_markdown and unquote(fragment) not in tree.anchors(resolved):
        return "anchor"
    return None


def _is_external(target: str) -> bool:
    bare = target.removeprefix("<")
    return not bare or bool(_SCHEME.match(bare)) or bare.startswith("//")


def check(root: Path) -> list[str]:
    """``<file>:<line>: <missing|anchor>: <target>`` for every broken relative link."""
    return _scan(root)[0]


def _scan(root: Path) -> tuple[list[str], int, int]:
    """The broken-link reports, the relative links checked, and the documents read."""
    tree = _Tree(root, _tracked(root))
    documents = sorted(path for path in tree.files if path.endswith(".md"))
    if not documents:
        raise DocLinksError(f"no tracked Markdown file found in {root}")
    problems: list[str] = []
    checked = 0
    for source in documents:
        for line, target in _targets(tree.read(source), source):
            if _is_external(target):
                continue
            checked += 1
            kind = _problem(tree, source, target)
            if kind:
                problems.append(f"{source}:{line}: {kind}: {target}")
    return problems, checked, len(documents)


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
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"OK: {checked} relative link(s) in {documents} Markdown file(s) resolve.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
