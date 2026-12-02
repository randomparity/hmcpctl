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

_REPO_ROOT = Path(__file__).resolve().parent.parent
_QUERY_TIMEOUT_SECONDS = 60

_BLOCKS = MarkdownIt("commonmark").disable("text_join")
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


def _record_source_range(rule: RuleFuncInlineType) -> RuleFuncInlineType:
    """Attach input offsets to tokens while leaving CommonMark's rule order intact."""

    def located(state: StateInline, silent: bool) -> bool:
        start = state.pos
        previous = len(state.tokens)
        matched = rule(state, silent)
        if matched and not silent and len(state.tokens) > previous:
            token = state.tokens[-1]
            token.meta["source_range"] = (start, state.pos)
        return matched

    return located


for _name, _rule in (
    ("backticks", backtick),
    ("html_inline", html_inline),
):
    _BLOCKS.inline.ruler.at(_name, _record_source_range(_rule))


def _inline_masks(
    tokens: list[Token], offset: int = 0
) -> Iterator[tuple[int, int, bool]]:
    for token in tokens:
        if token.type == "image" and (destination := token.meta.get("destination")):
            yield from _inline_masks(
                token.children or [], offset + destination.start + 2
            )
        elif "source_range" in token.meta and (
            token.type == "code_inline" or token.content.startswith("<!--")
        ):
            start, end = token.meta["source_range"]
            yield offset + start, offset + end, token.type == "html_inline"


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
    raw: str,
    prepared: str,
    content: str,
    tokens: list[Token],
) -> tuple[str, str, set[str]]:
    """Mask actual code spans and comments, keeping code visible for heading slugs."""
    anchors = {
        anchor.group(1)
        for token in tokens
        if token.type == "html_inline" and (anchor := _HTML_ANCHOR.match(token.content))
    }
    masks = list(_inline_masks(tokens))
    if not masks:
        return prepared, raw, anchors
    prose, headings = list(prepared), list(raw)
    positions = {p for start, end, _ in masks for p in (start, end - 1)}
    offsets = _delimiter_offsets(raw, content, positions) if raw != content else {}
    for start, end, comment in masks:
        start, end = offsets.get(start, start), offsets.get(end - 1, end - 1) + 1
        blank = re.sub(r"[^\n]", " ", raw[start:end])
        prose[start:end] = blank
        if comment:
            headings[start:end] = blank
    return "".join(prose), "".join(headings), anchors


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


def _views(
    text: str, source: str, tokens: list[Token], prepared: str
) -> Iterator[_SourceView]:
    """Use inline tokens in ordinary prose and preserve the existing raw HTML checker."""
    code, other = _block_lines(tokens, source)
    covered = code.copy()
    lines = text.split("\n")
    prepared_lines = prepared.split("\n") if text != prepared else lines
    raw_excluded = _raw_excluded_lines(lines, tokens)
    for token in tokens:
        if token.type != "inline" or token.map is None:
            continue
        start, end = token.map
        if not raw_excluded.isdisjoint(range(start, end)):
            continue
        prose, headings, html_anchors = _inline_views(
            "\n".join(lines[start:end]),
            "\n".join(prepared_lines[start:end]),
            token.content,
            token.children or [],
        )
        covered.update(range(start, end))
        yield _SourceView(start, prose, headings, set(), html_anchors)
    for offset, rendered in _legacy_views(prepared, code, other):
        prose = _CODE_SPAN.sub(_blank, rendered)
        html_anchors = {
            anchor
            for (line, _), anchor in _located(prose, _HTML_ANCHOR, 1)
            if offset + line not in covered
        }
        yield _SourceView(offset, prose, rendered, covered, html_anchors)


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
    for view in _views(text, source, _BLOCKS.parse(text), text):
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


class _Destination(NamedTuple):
    start: int
    end: int
    target: str
    resolved: str
    title: tuple[int, int] | None


def _locate_destination(rule: RuleFuncInlineType) -> RuleFuncInlineType:
    """Capture the source range on rendered links/images without parsing their titles twice."""

    def located(state: StateInline, silent: bool) -> bool:
        start, previous = state.pos, len(state.tokens)
        if not rule(state, silent):
            return False
        if silent:
            return True
        kind = "image" if rule is image else "link_open"
        token = next(t for t in state.tokens[previous:] if t.type == kind)
        resolved = str(token.attrs["src" if rule is image else "href"])
        target = resolved
        label_end = state.md.helpers.parseLinkLabel(state, start + (rule is image))
        direct = (
            state.src[label_end + 1 : label_end + 2] == "("
            and state.src[state.pos - 1] == ")"
        )
        title = None
        if direct:
            pos = label_end + 2
            while state.src[pos] in " \t\n":
                pos += 1
            dest = state.md.helpers.parseLinkDestination(state.src, pos, state.pos)
            end = dest.pos if dest.ok else pos
            target = state.src[pos:end]
            # CommonMark omits the title attribute for both an empty title and an absent one.
            title_text = state.src[end : state.pos - 1]
            if title_text.strip():
                title = (
                    end + len(title_text) - len(title_text.lstrip()),
                    end + len(title_text.rstrip()) - 1,
                )
        token.meta["destination"] = _Destination(
            start, state.pos, target, resolved, title
        )
        return True

    return located


_BLOCKS.inline.ruler.at("link", _locate_destination(link))
_BLOCKS.inline.ruler.at("image", _locate_destination(image))


class _Target(NamedTuple):
    line: int
    spelling: str
    resolved: str


class _TitledLink(NamedTuple):
    start: tuple[int, int]
    end: tuple[int, int]
    destinations: list[_Target]


def _block_titles(
    content: str,
    first: int,
    lines: list[str],
    tokens: list[Token],
    protected: list[tuple[tuple[int, int], tuple[int, int]]],
) -> list[_TitledLink]:
    groups: list[_TitledLink] = []
    parsed_lines = content.split("\n")
    starts = [0, *(match.end() for match in re.finditer("\n", content))]

    def position(pos: int) -> tuple[int, int]:
        index = bisect.bisect_right(starts, pos) - 1
        char = content[pos]
        # Quote and list prefixes precede the retained punctuation. An ATX
        # heading's stripped suffix cannot contain any of these delimiters.
        shift = lines[first + index].rfind(char) - parsed_lines[index].rfind(char)
        return first + index, pos - starts[index] + shift

    families: list[list[_Destination]] = []
    for token in tokens:
        destination = token.meta.get("destination")
        if destination is None:
            continue
        if not families or destination.start >= families[-1][0].end:
            families.append([])
        # Images inside a rendered link are tokens beside its opening token.
        # An image's alt-text children do not render as separate destinations.
        families[-1].append(destination)

    for family in families:
        if not any(
            d.title is not None and "\n" in content[d.start : d.end] for d in family
        ):
            continue
        outer = family[0]
        groups.append(
            _TitledLink(
                position(outer.start),
                position(outer.end - 1),
                [
                    _Target(position(d.start)[0] + 1, d.target, d.resolved)
                    for d in family
                ],
            )
        )
    if groups:
        # Protect all sibling titles in this inline block. A delimiter in one
        # title cannot open a code span that crosses another link.
        for family in families:
            for destination in family:
                if destination.title is not None:
                    first_pos, last_pos = destination.title
                    protected.append((position(first_pos), position(last_pos)))
    return groups


def _multiline_titles(text: str, blocks: list[Token]) -> tuple[list[_TitledLink], str]:
    lines = text.split("\n")
    protected: list[tuple[tuple[int, int], tuple[int, int]]] = []
    groups = [
        title
        for block in blocks
        if block.type == "inline"
        and block.map is not None
        and "\n" in block.content
        and "](" in block.content
        for title in _block_titles(
            block.content, block.map[0], lines, block.children or [], protected
        )
    ]
    for (first, start), (last, end) in protected:
        for index in range(first, last + 1):
            left = start if index == first else 0
            right = end + 1 if index == last else len(lines[index])
            line = lines[index]
            lines[index] = line[:left] + " " * (right - left) + line[right:]
    return groups, "\n".join(lines) if protected else text


def _located(
    prose: str, pattern: re.Pattern[str], group: int
) -> Iterator[tuple[tuple[int, int], str]]:
    starts = [0, *(match.end() for match in re.finditer("\n", prose))]
    for match in pattern.finditer(prose):
        if pattern is _LINK and _BLANK_LINE.search(match.group(1)):
            continue
        line = bisect.bisect_right(starts, match.start()) - 1
        yield (line, match.start() - starts[line]), match.group(group)


def _view_targets(
    prose: str, offset: int, code: set[int], titles: list[_TitledLink]
) -> Iterator[_Target]:
    lines = prose.split("\n")
    active = []
    first = bisect.bisect_left(titles, (offset, 0), key=lambda title: title.start)
    for index in range(first, len(titles)):
        title = titles[index]
        line, col = title.start
        if line >= offset + len(lines):
            break
        local = line - offset
        if (
            0 <= local < len(lines)
            and line not in code
            and lines[local][col : col + 1] in {"[", "!"}
        ):
            active.append(title)
            yield from title.destinations
    starts = [title.start for title in active]
    for pattern, group in [(_LINK, 2), (_REFERENCE, 1)]:
        for (line, column), target in _located(prose, pattern, group):
            position = offset + line, column
            index = bisect.bisect_right(starts, position) - 1
            if position[0] not in code and (index < 0 or position > active[index].end):
                yield _Target(offset + line + 1, target, target)


def _targets(text: str, source: str) -> list[_Target]:
    """Source location, original spelling and resolution target for each visible link."""
    blocks = _BLOCKS.parse(text)
    titles, prose_source = _multiline_titles(text, blocks)
    found: Counter[_Target] = Counter()
    for view in _views(text, source, blocks, prose_source):
        occurrences = Counter(
            _view_targets(view.prose, view.offset, view.excluded, titles)
        )
        for target, count in occurrences.items():
            found[target] = max(found[target], count)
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
        for target in _targets(tree.read(source), source):
            if _is_external(target.resolved):
                continue
            checked += 1
            kind = _problem(tree, source, target.resolved)
            if kind:
                problems.append(f"{source}:{target.line}: {kind}: {target.spelling}")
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
