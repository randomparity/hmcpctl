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
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

from markdown_it import MarkdownIt
from markdown_it.parser_inline import RuleFuncInlineType
from markdown_it.rules_block import StateBlock, html_block
from markdown_it.rules_inline import StateInline, backtick, html_inline, image, link
from markdown_it.token import Token

_REPO_ROOT = Path(__file__).resolve().parent.parent
_QUERY_TIMEOUT_SECONDS = 60

_BLOCKS = MarkdownIt("commonmark").disable("text_join")
_FENCE_BLOCKS = MarkdownIt("commonmark").disable(["html_block", "inline", "text_join"])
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
_COMMENT_END = re.compile(r"--!?>")
_VISIBLE_SUFFIX = re.compile(r"[ \t]*[^ \t\n]")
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


def _fence_rows(lines: list[str], first: int = 0) -> Iterator[tuple[int, int | None]]:
    """Yield each source line and the opening line of its enclosing legacy fence."""
    fence = ""
    opening = None
    for index in range(first, len(lines)):
        match = _FENCE.match(lines[index])
        if not fence and match:
            fence = match.group(1)
            opening = index
        elif (
            match
            and fence
            and match.group(1)[0] == fence[0]
            and len(match.group(1)) >= len(fence)
            and not match.group(2).strip()
        ):
            fence = ""
        yield index, opening
        if not fence:
            opening = None


def _without_fenced_code(
    lines: list[str], raw: Collection[int] = ()
) -> tuple[list[str], set[int]]:
    """Mask legacy fences and identify continuations of fences opened inside raw HTML."""
    masked = lines.copy()
    raw_fences: set[int] = set()
    for index, opening in _fence_rows(lines):
        if opening is not None:
            masked[index] = ""
            if opening in raw:
                raw_fences.add(index)
    return masked, raw_fences


class _RawFenceMask:
    """Advance through raw HTML in source order, skipping recognized comment bodies."""

    def __init__(self, lines: list[str], raw: set[int]):
        self.lines = lines
        self.raw = raw
        self.rows = _fence_rows(lines)
        self.line = -1
        self.opening: int | None = None

    def masks(self, line: int) -> bool:
        while self.line < line:
            self.line, self.opening = next(self.rows)
        return self.opening is not None and self.opening in self.raw

    def skip_comment(self, first: int, last: int) -> None:
        # Keep a fence opened outside this comment. Its closer still belongs
        # to that outer context. Fences within the comment end with it.
        if self.opening is None or self.opening >= first:
            self.rows = _fence_rows(self.lines, last + 1)
            self.line = last
            self.opening = None


def _legacy_prose(text: str) -> str:
    lines, _ = _without_fenced_code(text.split("\n"))
    return "\n".join(lines)


class _CommentOpeners(HTMLParser):
    """Locate comment delimiters in raw HTML, leaving quoted attributes intact."""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=False)
        self.positions: list[tuple[int, int]] = []
        self.fragments: list[str] = []
        self.deferred = self.deferred_tag_end = False
        self.feed(source)

    def feed(self, data: str) -> None:
        if not data:
            return
        self.fragments.append(data)
        position = self.getpos()
        expected_length = len(self.rawdata) + len(data)
        super().feed(data)
        # A processed chunk advances the input position or joins rawdata.
        self.deferred = (
            self.getpos() == position and len(self.rawdata) < expected_length
        )
        self.deferred_tag_end = self.deferred and (self.deferred_tag_end or ">" in data)

    def complete_probe(self) -> _CommentOpeners:
        # On newer Python patches a short feed after an unfinished token may
        # remain queued. Replay this bounded block or line in one feed so both
        # callbacks and unfinished lexical state describe the entire probe.
        if self.deferred:
            return _CommentOpeners("".join(self.fragments))
        return self

    def handle_comment(self, data: str) -> None:
        line, column = self.getpos()
        self.positions.append((line - 1, column))

    def raw_text_end(self, source: str, pos: int) -> int:
        if not self.cdata_elem:
            return pos
        closer = re.compile(rf"</{re.escape(self.cdata_elem)}\s*>", re.IGNORECASE)
        # HTMLParser can retain the start of an end tag across consecutive
        # feeds. Its final angle bracket may lie in the next Markdown block.
        start = self.rawdata.rfind("<")
        if start >= 0:
            end = source.find(">", pos)
            if end < 0:
                return len(source)
            if closer.fullmatch(self.rawdata[start:] + source[pos : end + 1]):
                return end + 1
        match = closer.search(source, pos)
        return match.end() if match else len(source)

    def feed_masked(self, source: str, start: int, end: int) -> _CommentOpeners:
        """Keep HTML raw text visible to its parser inside a Markdown mask."""
        # A queued tag may already have changed raw-text mode. A closing angle
        # here can also finish a queued end-tag prefix inside the current mask.
        parser = self
        if self.deferred_tag_end or (self.cdata_elem and ">" in source[start:end]):
            parser = self.complete_probe()
        stop = min(parser.raw_text_end(source, start), end)
        parser.feed(source[start:stop] + " " * (end - stop))
        return parser


def _literal_end(parser: _CommentOpeners, source: str, pos: int) -> int:
    """Carry an unfinished tag or raw-text element past a Markdown block boundary."""
    if parser.cdata_elem:
        return parser.raw_text_end(source, pos)
    if not re.match(r"</?[a-z]", parser.rawdata, re.IGNORECASE):
        return pos
    quote = ""
    delimiters = re.compile(r"""["'>]""")
    for part, first in ((parser.rawdata, 0), (source, pos)):
        for match in delimiters.finditer(part, first):
            char = match.group()
            if char == quote:
                quote = ""
            elif not quote:
                if char == ">":
                    parser.feed(source[pos : match.end()])
                    # This probe ends at a complete tag. Flush deferred feeds
                    # before inspecting the raw-text mode selected by that tag.
                    parser.close()
                    return parser.raw_text_end(source, match.end())
                quote = char
    return len(source)


def _comment_stop(state: StateBlock, opening: int) -> int:
    pos = opening + 4
    if state.src.startswith((">", "->"), pos):
        return state.src.index(">", pos) + 1
    protected: dict[int, int] = state.env["balanced_fences"]
    while match := _COMMENT_END.search(state.src, pos):
        line = bisect.bisect_left(state.eMarks, match.start())
        if line not in protected or state.bMarks[protected[line]] <= opening:
            return match.end()
        pos = match.end()
    return len(state.src)


def _continue_comment(state: StateBlock, opening: int) -> int:
    ranges: list[tuple[int, int]] = state.env["raw_comments"]
    while True:
        stop = _comment_stop(state, opening)
        ranges.append((opening, stop))
        state.env["raw_fences"].skip_comment(
            bisect.bisect_left(state.eMarks, opening),
            bisect.bisect_left(state.eMarks, stop),
        )
        next_opening = _suffix_comment(state, stop)
        if next_opening is None:
            return stop
        opening = next_opening


def _suffix_tokens(state: StateBlock, stop: int) -> list[Token]:
    line = bisect.bisect_left(state.eMarks, stop)
    suffix = state.src[stop : state.eMarks[line]]
    if "<" not in suffix:
        return []
    # A second comment can begin after the closer, in ordinary Markdown.
    # The inline tokenizer keeps code, titles and escaped openers literal.
    blank = _BLANK_LINE.search(state.src, stop)
    # Resolve a wrapped title or code span in its entire inline block before
    # deciding whether this line has an opening delimiter at all.
    blocks = _BLOCKS.parse(
        "-->" + state.src[stop : blank.start() if blank else len(state.src)]
    )
    first = next(token for token in blocks if token.type == "inline")
    return _BLOCKS.parseInline(first.content + "\n-->")[0].children or []


def _suffix_comment(state: StateBlock, stop: int) -> int | None:
    end = state.eMarks[bisect.bisect_left(state.eMarks, stop)]
    if state.src.find("<!--", stop, end) < 0:
        return None
    parser = _html_after_closer(state, stop)
    if parser.rawdata.startswith("<!--"):
        parser.feed("-->")
    parser.close()
    return next(
        (
            pos
            for _, col in parser.positions
            if state.src.startswith("<!--", pos := stop - 3 + col)
        ),
        None,
    )


def _html_after_closer(state: StateBlock, stop: int) -> _CommentOpeners:
    # Carry real tags, including unfinished attributes, into the next source
    # line. Code, link titles and literal comment openers cannot change HTML state.
    end = state.eMarks[bisect.bisect_left(state.eMarks, stop)]
    suffix = "-->" + state.src[stop:end]
    tokens = _suffix_tokens(state, stop)
    masks = [
        (left, right) for left, right, comment in _inline_masks(tokens) if not comment
    ]
    masks.extend(
        (match.end() - 1, match.end())
        for match in re.finditer(r"(\\+)<", suffix)
        if len(match.group(1)) % 2
    )
    masks.extend(
        token.meta["link_suffix"] for token in tokens if "link_suffix" in token.meta
    )
    parser = _CommentOpeners("")
    pos = 0
    for left, right in sorted(masks):
        left, right = max(pos, left), min(right, len(suffix))
        if left >= right:
            continue
        parser.feed(suffix[pos:left])
        parser = parser.feed_masked(suffix, left, right)
        pos = right
    parser.feed(suffix[pos:] + "\n")
    return parser.complete_probe()


def _raw_html_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    if not html_block(state, start, end, silent):
        return False
    if silent:
        return True
    lines = state.tokens[-1].content.split("\n")
    boundary = state.eMarks[state.line - 1]
    parser = _CommentOpeners("")
    origin = line = start
    stop = boundary
    while line < state.line:
        part = lines[line - start]
        if state.env["raw_fences"].masks(line):
            parser = parser.feed_masked(part, 0, len(part))
        else:
            parser.feed(part)
        parser.feed("\n")
        if line + 1 == state.line:
            parser = parser.complete_probe()
        if parser.rawdata.startswith("<!--"):
            # Only its opening position is needed from this probe. The source
            # scanner finds the real end and constructs a fresh parser there.
            parser.feed("-->")
            parser.close()
        for relative, col in parser.positions:
            source_line = origin + relative
            raw = state.src[state.bMarks[source_line] : state.eMarks[source_line]]
            shift = raw.rfind("<!--") - lines[source_line - start].rfind("<!--")
            opening = state.bMarks[source_line] + shift + col
            if state.src.startswith("<!--", opening):
                break
        else:
            parser.positions.clear()
            line += 1
            continue
        stop = _continue_comment(state, opening)
        # A protected delimiter can keep the comment open beyond the end
        # HTMLParser would choose. Resume only after the actual closing line.
        origin = bisect.bisect_left(state.eMarks, stop)
        line = origin + 1
        parser = _html_after_closer(state, stop)
        boundary = max(boundary, state.eMarks[origin])
    # A raw-text end tag can share its physical line with another start tag
    # or comment. Parse the visible suffix before advancing to the next line.
    while (literal_end := _literal_end(parser, state.src, boundary)) > boundary:
        stop = literal_end
        if (opening := _suffix_comment(state, stop)) is not None:
            stop = _continue_comment(state, opening)
        parser = _html_after_closer(state, stop)
        boundary = state.eMarks[bisect.bisect_left(state.eMarks, stop)]
    state.env["raw_end"] = stop
    state.line = max(state.line, min(end, bisect.bisect_left(state.eMarks, stop) + 1))
    return True


def _raw_continuation(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    stop = state.env.get("raw_end", 0)
    if state.bMarks[start] >= stop:
        return False
    if not silent:
        state.line = min(end, bisect.bisect_left(state.eMarks, stop) + 1)
    return True


_COMMENT_BLOCKS = MarkdownIt("commonmark").disable(["inline", "text_join"])
_COMMENT_BLOCKS.block.ruler.at(
    "html_block", _raw_html_block, {"alt": ["paragraph", "reference", "blockquote"]}
)
_COMMENT_BLOCKS.block.ruler.before(
    "code", "raw_comment_continuation", _raw_continuation
)


def _visible_document(text: str) -> tuple[str, list[Token]]:
    blocks = _BLOCKS.parse(text)
    if "<!--" not in text:
        return text, blocks
    balanced = {}
    # Classify fences inside the raw HTML itself. A final newline makes every
    # content line countable, including the last line of an unclosed fence.
    for token in _FENCE_BLOCKS.parse(text + "\n"):
        if token.type == "fence" and token.map:
            first, end = token.map
            if token.content.count("\n") == end - first - 2:
                balanced.update(dict.fromkeys(range(first, end), first))
    ranges: list[tuple[int, int]] = []
    raw = {
        line
        for token in blocks
        if token.type == "html_block" and token.map is not None
        for line in range(*token.map)
    }
    raw_fences = _RawFenceMask(text.split("\n"), raw)
    _COMMENT_BLOCKS.parse(
        text,
        {"raw_comments": ranges, "balanced_fences": balanced, "raw_fences": raw_fences},
    )
    if not ranges:
        return text, blocks
    pieces = []
    after_closer = set()
    start = line = 0
    for left, right in ranges:
        gap = "\n" * text.count("\n", left, right)
        # A closer followed by prose still makes this a prose line, even
        # when four spaces separate the delimiter from its visible suffix.
        if _VISIBLE_SUFFIX.match(text, right):
            gap += text[right - 3 : right]
        elif not gap:
            gap = " "
        line += text.count("\n", start, right)
        after_closer.add(line + 1)
        pieces.extend((text[start:left], gap))
        start = right
    pieces.append(text[start:])
    lines = "".join(pieces).split("\n")
    # Closing-line text remains visible as Markdown prose. Keep that new
    # paragraph from absorbing an existing indented example on the next line.
    for token in blocks:
        if token.type == "code_block" and token.map and token.map[0] in after_closer:
            first, end = token.map
            lines[first:end] = [""] * (end - first)
    visible = "\n".join(lines)
    return visible, _BLOCKS.parse(visible)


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


def _prose_ranges(
    size: int, code: set[int], other: set[int]
) -> Iterator[tuple[int, int]]:
    yield 0, size
    if code:
        start = 0
        for end in [*sorted(code | other), size]:
            if start < end:
                yield start, end
            start = end + 1


def _raw_excluded_lines(lines: list[str], raw: set[int]) -> set[int]:
    """Delegate legacy comments and fences originating in raw HTML to the existing checker."""
    if not raw:
        return set()
    _, fences = _without_fenced_code(lines, raw)
    return fences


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
    ranges = list(_prose_ranges(len(lines), code, other))
    raw = {
        index
        for token in tokens
        if token.type == "html_block" and token.map is not None
        for index in range(*token.map)
    }
    raw_excluded = {
        start + index
        for start, end in ranges
        for index in _raw_excluded_lines(
            lines[start:end], {i - start for i in range(start, end) if i in raw}
        )
    }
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
    for offset, end in ranges:
        rendered = _legacy_prose("\n".join(prepared_lines[offset:end]))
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
    text, blocks = _visible_document(text)
    for view in _views(text, source, blocks, text):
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
            token.meta["link_suffix"] = (label_end + 1, state.pos)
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
        titled = [d.title for d in family if d.title is not None]
        if not titled:
            continue
        for first_pos, last_pos in titled:
            protected.append((position(first_pos), position(last_pos)))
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
    return groups


def _titled_links(text: str, blocks: list[Token]) -> tuple[list[_TitledLink], str]:
    lines = text.split("\n")
    protected: list[tuple[tuple[int, int], tuple[int, int]]] = []
    groups = [
        title
        for block in blocks
        if block.type == "inline" and block.map is not None and "](" in block.content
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
    text, blocks = _visible_document(text)
    titles, prose_source = _titled_links(text, blocks)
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
