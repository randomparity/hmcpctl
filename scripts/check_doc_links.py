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
    uv run --no-sync python scripts/check_doc_links.py [--repo-root <path>]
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
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from markdown_it import MarkdownIt
from markdown_it.parser_inline import RuleFuncInlineType
from markdown_it.rules_block import StateBlock, html_block
from markdown_it.rules_inline import StateInline, backtick, html_inline, image
from markdown_it.token import Token
from markdown_it.utils import EnvType

_REPO_ROOT = Path(__file__).resolve().parent.parent
_QUERY_TIMEOUT_SECONDS = 60

_BLOCK_PARSER = MarkdownIt("commonmark", {"inline_definitions": True}).disable(
    ["inline", "text_join"]
)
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
_HTML_COMMENT_END = re.compile(r"--!?>")
_MASK_BOUNDARY = re.compile(r"(?=`|<!--|-->)")
_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_ATX = re.compile(
    r"^(?:[ \t]*(?:>|[-*+]|\d+[.)])[ \t]*)* {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$"
)
_HTML_ANCHOR = re.compile(
    r"<a\s[^>]*\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE
)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class DocLinksError(Exception):
    """The guard could not read or check its inputs."""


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


class _HtmlComments(HTMLParser):
    """Locate real comment openers, excluding tag attributes and raw-text elements."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=False)
        self.starts: list[int] = []
        self._lines = [0, *(match.end() for match in re.finditer("\n", text))]
        # Close an unfinished comment for handle_comment; its real ending is
        # looked up in the full document, beyond this CommonMark block if needed.
        self.feed(text + "-->")

    def handle_comment(self, data: str) -> None:
        line, column = self.getpos()
        self.starts.append(self._lines[line - 1] + column)


def _extend_html_comments(state: StateBlock, first: int, start: int, end: int) -> None:
    """Record raw comment ranges and consume their continuation in this container."""
    ranges = state.env.setdefault("html_comment_ranges", [])
    while first < (last := state.eMarks[state.line - 1]):
        block = state.src[first:last]
        if "<!--" not in block:
            break
        for position in _HtmlComments(block).starts:
            opening = first + position
            if not state.src.startswith("<!--", opening):
                continue
            closer = _HTML_COMMENT_END.search(state.src, opening + 2)
            stop = closer.end() if closer else len(state.src)
            if not ranges or opening >= ranges[-1][1]:
                ranges.append((opening, stop))
        if not ranges or ranges[-1][1] <= last:
            break
        first = ranges[-1][1]
        state.line = min(end, bisect.bisect_left(state.eMarks, first, lo=start) + 1)


def _raw_html_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    if not html_block(state, start, end, silent):
        return False
    if not silent:
        _extend_html_comments(state, state.bMarks[start], start, end)
        state.tokens[-1].map = [start, state.line]
    return True


def _comment_continuation(
    state: StateBlock, start: int, end: int, silent: bool
) -> bool:
    """Carry a raw HTML comment out of a list item or blockquote, if necessary."""
    ranges = state.env.get("html_comment_ranges")
    if not ranges or not ranges[-1][0] <= state.bMarks[start] < ranges[-1][1]:
        return False
    if not silent:
        state.line = min(
            end, bisect.bisect_left(state.eMarks, ranges[-1][1], lo=start) + 1
        )
        _extend_html_comments(state, ranges[-1][1], start, end)
        token = state.push("html_block", "", 0)
        token.map = [start, state.line]
    return True


_BLOCK_PARSER.block.ruler.at(
    "html_block", _raw_html_block, {"alt": ["paragraph", "reference", "blockquote"]}
)
_BLOCK_PARSER.block.ruler.before(
    "code", "raw_comment_continuation", _comment_continuation
)


def _record_source_range(rule: RuleFuncInlineType) -> RuleFuncInlineType:
    """Attach input offsets to tokens while leaving CommonMark's rule order intact."""

    def located(state: StateInline, silent: bool) -> bool:
        start = state.pos
        previous = len(state.tokens)
        matched = rule(state, silent)
        if matched and not silent and len(state.tokens) > previous:
            state.tokens[-1].meta["source_range"] = (start, state.pos)
        return matched

    return located


for _name, _rule in (
    ("backticks", backtick),
    ("html_inline", html_inline),
    ("image", image),
):
    _BLOCK_PARSER.inline.ruler.at(_name, _record_source_range(_rule))


def _inline_masks(
    tokens: list[Token], offset: int = 0
) -> Iterator[tuple[int, int, bool]]:
    for token in tokens:
        if "source_range" not in token.meta:
            continue
        start, end = token.meta["source_range"]
        if token.type == "image":
            # Image children are tokenized from the label substring following '!['.
            yield from _inline_masks(token.children or [], offset + start + 2)
        elif token.type == "code_inline" or token.content.startswith("<!--"):
            yield offset + start, offset + end, token.type == "html_inline"


def _inline_views(block: str, content: str, environment: EnvType) -> tuple[str, str]:
    """Mask actual code spans and comments, keeping code visible for heading slugs."""
    prose = list(block)
    headings = prose.copy()
    tokens = _BLOCK_PARSER.inline.parse(content, _BLOCK_PARSER, environment, [])
    masks = list(_inline_masks(tokens))
    if not masks:
        return block, block
    # CommonMark strips container markers and indentation from inline content. None
    # contains a backtick or comment delimiter, so their positions pair in order.
    source_offsets = (
        {
            parsed.start(): raw.start()
            for parsed, raw in zip(
                _MASK_BOUNDARY.finditer(content),
                _MASK_BOUNDARY.finditer(block),
                strict=True,
            )
        }
        if block != content
        else {}
    )
    for start, end, comment in masks:
        if source_offsets:
            closing_width = 3 if comment else 1
            start = source_offsets[start]
            end = source_offsets[end - closing_width] + closing_width
        blank = re.sub(r"[^\n]", " ", block[start:end])
        prose[start:end] = blank
        if comment:
            headings[start:end] = blank
    return "".join(prose), "".join(headings)


def _visible_source(text: str, source: str) -> tuple[str, str]:
    """Return prose and heading source; headings retain their inline-code text."""
    limit = _BLOCK_PARSER.options.maxNesting
    environment: EnvType = {}
    tokens = _BLOCK_PARSER.parse(text, environment)
    visible_text = list(text)
    for first, last in environment.get("html_comment_ranges", []):
        visible_text[first:last] = re.sub(r"[^\n]", " ", text[first:last])
    prose = "".join(visible_text).split("\n")
    headings = prose.copy()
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
        if token.type in {"code_block", "fence"}:
            prose[start:end] = headings[start:end] = [""] * (end - start)
        elif token.type in {"inline", "html_block", "definition"}:
            block = "\n".join(prose[start:end])
            content = token.content if token.type == "inline" else block
            visible, heading = _inline_views(block, content, environment)
            prose[start:end] = visible.split("\n")
            headings[start:end] = heading.split("\n")
    return "\n".join(prose), "\n".join(headings)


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
    prose, headings = _visible_source(text, source)
    html.update(_HTML_ANCHOR.findall(prose))
    for line in headings.split("\n"):
        heading = _ATX.match(line)
        if heading:
            base = slugify(heading.group(1))
            slug = base
            while slug in slugs:
                seen[base] += 1
                slug = f"{base}-{seen[base]}"
            slugs.add(slug)
    return html | slugs


def _targets(text: str, source: str) -> list[tuple[int, str]]:
    """``(line, target)`` for each link and reference definition outside code."""
    prose, _ = _visible_source(text, source)
    starts = [0] + [offset + 1 for offset, char in enumerate(prose) if char == "\n"]
    found = [
        (match.start(), match.group(2))
        for match in _LINK.finditer(prose)
        if not _BLANK_LINE.search(match.group(1))
    ]
    found += [(match.start(), match.group(1)) for match in _REFERENCE.finditer(prose)]
    return sorted(
        (bisect.bisect_right(starts, offset), target) for offset, target in found
    )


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
