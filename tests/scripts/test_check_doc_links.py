"""Tests for the relative Markdown link and anchor gate (scripts/check_doc_links.py).

Every fixture repository holds at least one link that must resolve and, where the
case is about a report, exactly one that must not. Asserting the whole report list
keeps a case from passing because the guard read nothing at all.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).parents[2] / "scripts" / "check_doc_links.py"
MODULE_SPEC = importlib.util.spec_from_file_location("check_doc_links", MODULE_PATH)
assert MODULE_SPEC is not None
assert MODULE_SPEC.loader is not None
check_doc_links = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(check_doc_links)

pytestmark = pytest.mark.usefixtures("isolated_git")


def _git(root: Path, *args: str) -> None:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", "-C", str(root), *args], env=environment, check=True)


def _repo(root: Path, files: dict[str, str | bytes]) -> Path:
    """A git repository at *root* tracking exactly *files*."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "--quiet")
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    _git(root, "add", "--all")
    return root


def _report(root: Path) -> list[str]:
    return check_doc_links.check(root)


def test_missing_file_is_reported(tmp_path, capsys):
    root = _repo(
        tmp_path / "repo",
        {
            "README.md": "See [guide](docs/guide.md) and [gone](docs/gone.md).\n",
            "docs/guide.md": "# Guide\n",
        },
    )
    assert check_doc_links.main(["--repo-root", str(root)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        "README.md:1: missing: docs/gone.md"
    ]


@pytest.mark.parametrize(
    ("good", "bad", "reported"),
    [
        pytest.param("[a](/docs/x.md)", "[a](/docs/y.md)", "/docs/y.md", id="rooted"),
        pytest.param("[a](#top)", "[a](#bottom)", "#bottom", id="self-fragment"),
        pytest.param("[a](<x.md>)", "[a](<y.md>)", "<y.md>", id="angle"),
        pytest.param('[a](x.md "t")', '[a](y.md "t")', "y.md", id="title"),
        pytest.param("[a]: x.md", "[b]: y.md", "y.md", id="reference-definition"),
        pytest.param(
            "[a](x.md?plain=1)", "[a](y.md?plain=1)", "y.md?plain=1", id="query"
        ),
        pytest.param("[a](sp%20ace.md)", "[a](no%20pe.md)", "no%20pe.md", id="percent"),
        pytest.param(
            "[a](#caf%C3%A9)", "[a](#caf%C3%A8)", "#caf%C3%A8", id="percent-fragment"
        ),
        pytest.param("![a](img.png)", "![a](gone.png)", "gone.png", id="image"),
        pytest.param(
            "[wrapped\ntext](x.md)", "[wrapped\ntext](y.md)", "y.md", id="wrapped"
        ),
        pytest.param("[a](../docs/)", "[a](../nodir/)", "../nodir/", id="directory"),
        pytest.param("[a](../)", "[a](../../)", "../../", id="repository-root"),
    ],
)
def test_resolution_forms(tmp_path, good, bad, reported):
    root = _repo(
        tmp_path / "repo",
        {
            "docs/page.md": f"# Top\n\n{good}\n\n{bad}\n\n# Café\n",
            "docs/x.md": "# X\n",
            "docs/sp ace.md": "# S\n",
            "docs/img.png": "png\n",
        },
    )
    line = 4 + good.count("\n") + 1
    assert _report(root) == [f"docs/page.md:{line}: " + _kind(reported) + reported]


def _kind(target: str) -> str:
    return "anchor: " if target.startswith("#") else "missing: "


@pytest.mark.parametrize(
    ("heading", "slug"),
    [
        ("Plain Title", "plain-title"),
        ("`code` and **bold**", "code-and-bold"),
        ("A [link](https://example.test) here", "a-link-here"),
        ("Q&A: what? (yes)", "qa-what-yes"),
        ("Keep_under-score", "keep_under-score"),
        ("<span>Tagged</span> text", "tagged-text"),
        ("Trailing hashes ##", "trailing-hashes"),
    ],
)
def test_slugify(heading, slug):
    assert check_doc_links.anchors(f"## {heading}\n") == {slug}


def test_duplicate_heading_suffix():
    text = "# Same\n\n```sh\n# Same\n```\n\n## Same\n\n### Same\n"
    assert check_doc_links.anchors(text) == {"same", "same-1", "same-2"}


def test_duplicate_suffix_skips_a_literal_suffixed_heading():
    text = '# Same\n# Same\n# Same 1\n<a id="other"></a>\n# Other\n'
    assert check_doc_links.anchors(text) == {"same", "same-1", "same-1-1", "other"}
    assert check_doc_links.anchors("# A\n# A 1\n# A\n") == {"a", "a-1", "a-2"}


def test_quoted_and_listed_headings_are_anchors():
    text = "> # Quoted\n- # Listed\n1. ## Numbered\n"
    assert check_doc_links.anchors(text) == {"quoted", "listed", "numbered"}


def test_html_anchor(tmp_path):
    root = _repo(
        tmp_path / "repo",
        {
            "a.md": (
                '<a id="kept"></a>\n<a name="named"></a>\n# H\n'
                '`<a id="absent"></a>`\n<!--\n# absent\n-->\n'
            ),
            "b.md": "[x](a.md#kept) [y](a.md#named) [z](a.md#absent)\n",
        },
    )
    assert _report(root) == ["b.md:1: anchor: a.md#absent"]


def test_external_and_code_links_skipped(tmp_path):
    page = (
        "[web](https://example.test/x.md) [mail](mailto:a@example.test)\n"
        "[proto](//example.test/x.md) [ok](x.md)\n"
        "`[span](gone-span.md)`\n"
        "\n"
        "```\n```md\n[fenced](gone-fenced.md)\n```\n"
        "~~~\n[tilde](gone-tilde.md)\n~~~\n"
        "[^1]: footnote text\n"
        "[split by\n\na blank line](gone-split.md)\n"
        "<!-- [commented](gone-comment.md) -->\n"
        "[real](gone-real.md)\n"
    )
    root = _repo(tmp_path / "repo", {"page.md": page, "x.md": "# X\n"})
    assert _report(root) == ["page.md:17: missing: gone-real.md"]


@pytest.mark.parametrize(
    ("prefix", "indent"),
    [
        ("", "    "),
        ("# Heading\n", "\t"),
        ("- Item\n\n", "      "),
        ("10. Item\n\n", "        "),
    ],
)
def test_indented_code_skips_examples_and_preserves_line_numbers(
    tmp_path, prefix, indent
):
    page = (
        f"{prefix}{indent}[example](literal.md)\n"
        f"{indent}```\n"
        "\n[ok](page.md) [broken](real.md)\n"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [f"page.md:{prefix.count(chr(10)) + 4}: missing: real.md"]


@pytest.mark.parametrize("prefix", ["Paragraph\n", "- Item\n\n", "10. Item\n\n"])
def test_indented_continuation_checks_real_links(tmp_path, prefix):
    page = f"{prefix}    [ok](page.md) [broken](real.md)\n"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [f"page.md:{prefix.count(chr(10)) + 1}: missing: real.md"]


@pytest.mark.parametrize(
    ("page", "reports"),
    [
        (
            "- ```sample``` [real](one.md)\n\n[real](two.md)",
            [(1, "one.md"), (3, "two.md")],
        ),
        ("- ```txt\n  literal\n\n[real](missing.md)", [(4, "missing.md")]),
        ("[Note]: page.md is current\n    [real](missing.md)", [(2, "missing.md")]),
        ("<!-- draft\n~~~md\n[example](literal.md)\n~~~", []),
        (
            "- item\n> quote\n\n    [example](literal.md)\n[real](real.md)",
            [(5, "real.md")],
        ),
        ("Title\n--\n    [example](literal.md)\n[real](real.md)", [(4, "real.md")]),
        ("Introduction\n[ref]: page.md\n    [real](missing.md)", [(3, "missing.md")]),
        (
            "<!-- note\nends -->\n    [example](literal.md)\n[real](real.md)",
            [(4, "real.md")],
        ),
        (
            "- " * 9 + "item\nlazy continuation\n\n    [real](real.md)",
            [(4, "real.md")],
        ),
        ("- first\nlazy continuation\n\n    [real](missing.md)", [(4, "missing.md")]),
        ("> quoted paragraph\n    [real](missing.md)", [(2, "missing.md")]),
        (
            "Use `<!--` to open a comment.\n\n    -->\n\n[real](real.md)\n\n<!-- end -->",
            [(5, "real.md")],
        ),
        (
            '[ref]: page.md "literal `[example](literal.md)`"\n\n[real](gone.md)',
            [(3, "gone.md")],
        ),
        (
            '[syntax](page.md "Type `") and [guide](missing.md) <!-- literal ` -->',
            [(1, "missing.md")],
        ),
        (
            '> [syntax](page.md\n> "Type `") and [guide](missing.md) <!-- literal ` -->',
            [(2, "missing.md")],
        ),
        (
            '![`[example](ghost.md)`](page.md "Type `") [guide](missing.md) <!-- literal ` -->',
            [(1, "missing.md")],
        ),
        ("<!-- [hidden](ghost.md) --->\n[after](missing.md)", [(2, "missing.md")]),
        ("- A lone `\n- [real](missing.md) <!-- ` -->", [(2, "missing.md")]),
        (
            "A lone ` and [real](missing.md)\n<!-- ` [example](ignored.md) -->",
            [(1, "missing.md")],
        ),
        ("<!-- `code` [example](literal.md) -->\n[real](real.md)", [(2, "real.md")]),
        ("<!-- note -->\n    [example](literal.md)\n[real](real.md)", [(3, "real.md")]),
    ],
)
def test_code_at_paragraph_boundaries(tmp_path, page, reports):
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        f"page.md:{line}: missing: {target}" for line, target in reports
    ]


@pytest.mark.parametrize(
    "nested",
    [
        "- " * 10 + "    `\n# [real](gone.md) `",
        "- " * 11 + "# H\nplain\n\n    [literal](literal.md)",
        "> " * 20 + "nested",
        "> " * 19 + "- item",
    ],
)
@pytest.mark.parametrize("linked", [False, True], ids=["document", "fragment-target"])
def test_nesting_limit_reports_document_and_opening_line(
    tmp_path, capsys, nested, linked
):
    files = {"nested.md": "# Section\n\n" + nested}
    if linked:
        files["a.md"] = "[target](nested.md#section)\n"
        # A later scan of nested.md cannot produce the expected result: this
        # intervening document would fail first if fragment lookup skipped it.
        files["middle.md"] = "> " * 20 + "another deep document"
    root = _repo(tmp_path / "repo", files)
    assert check_doc_links.main(["--repo-root", str(root)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == (
        "ERROR: nested.md:3: Markdown nesting limit reached (20 token levels); "
        "reduce list or blockquote nesting so the document can be checked.\n"
    )


@pytest.mark.parametrize("literal", ["<!--", "A lone `", "~~~"])
def test_literal_delimiter_cannot_hide_the_following_link(tmp_path, literal):
    page = f"    {literal}\n[real](missing.md) ` -->\n"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:2: missing: missing.md"]


def test_paragraph_and_indented_fence_markers_cannot_hide_a_link(tmp_path):
    page = "Paragraph\n    ~~~\n\n    ~~~\n[real](gone.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:5: missing: gone.md"]


def test_indented_example_cannot_join_separate_parts_of_a_link(tmp_path):
    page = "[example](\n\n    literal ~~~\nmissing.md)\n\n[real](page.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == []


def test_literal_fence_does_not_expose_an_unclosed_comment(tmp_path):
    page = "    ~~~\n<!--\n[example](ghost.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == []


def test_indented_anchors_do_not_resolve_fragments(tmp_path):
    page = "    <a id='ghost'></a>\n    > # Ghost\n\n[example](#ghost)\n"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:4: anchor: #ghost"]


@pytest.mark.parametrize(
    ("count", "visible"), [(1, True), (2, False), (3, True), (4, False)]
)
def test_backtick_escapes_beside_comment(tmp_path, count, visible):
    slashes = "\\" * count
    page = (
        f"Type {slashes}` then [guide](missing.md) <!-- literal ` -->\n"
        f"\n{slashes}<!-- [comment](comment.md) -->\n"
        "\n[after](after.md)\n"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    expected = (
        ["page.md:1: missing: missing.md", "page.md:3: missing: comment.md"]
        if visible
        else []
    )
    assert _report(root) == [*expected, "page.md:5: missing: after.md"]


@pytest.mark.parametrize("slashes, visible", [(1, True), (2, False)])
def test_escaped_comment_opener_preserves_rendered_html_anchor(
    tmp_path, slashes, visible
):
    page = "\\" * slashes + "<!-- <a id='jump'></a> -->\n\n[go](#jump)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ([] if visible else ["page.md:3: anchor: #jump"])


def test_inline_escapes_preserve_existing_raw_comment_mask(tmp_path):
    page = (
        "<details>\n<!-- draft\n\n[ghost](ghost.md) <a id='ghost'></a>\n-->\n</details>\n\n"
        r"Type \` then [live](gone.md) <!-- literal ` -->"
        "\n\n[jump](#ghost)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:8: missing: gone.md",
        "page.md:10: anchor: #ghost",
    ]


def test_html_anchor_example_in_link_title_cannot_resolve_fragment(tmp_path):
    page = """[help](page.md "Type `<a id='ghost'></a>`")

[jump](#ghost)"""
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:3: anchor: #ghost"]


def test_fenced_closer_cannot_end_legacy_raw_comment(tmp_path):
    page = (
        "<details>\n<!-- draft\n\n~~~\n-->\n~~~\n\n"
        "[ghost](ghost.md) <a id='ghost'></a>\n\n-->\n</details>\n\n[jump](#ghost)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:13: anchor: #ghost"]


@pytest.mark.parametrize("outer", ["page.md", "missing.md"])
def test_wrapped_quote_link_title_contains_a_literal_link(tmp_path, outer):
    page = f'> [help]({outer}\n> "Type `[example](ghost.md)`")'
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == (
        [] if outer == "page.md" else ["page.md:1: missing: missing.md"]
    )


def test_legacy_fence_opened_in_raw_html_owns_following_inline_block(tmp_path):
    page = (
        '[jump](#ghost)\n\n<details>\n~~~\n\n[hidden](ghost.md) <a id="ghost"></a>\n\n'
        "</details>\n~~~"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:1: anchor: #ghost"]


def test_inline_code_cannot_pair_backticks_across_list_items(tmp_path):
    page = "- A lone `\n- [one](one.md) ` [two](two.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:2: missing: one.md", "page.md:2: missing: two.md"]


@pytest.mark.parametrize(
    ("outer", "images", "expected"),
    [
        ("page.md", ["absent.png"], [(2, "absent.png")]),
        (
            "absent.md",
            ["absent.png", "other.png"],
            [(1, "absent.md"), (2, "absent.png"), (3, "other.png")],
        ),
        ("page.md", ["icon.png"], []),
    ],
)
def test_multiline_titled_link_and_rendered_images(tmp_path, outer, images, expected):
    label = "\n".join(f"> ![icon]({image})" for image in images)
    page = f'> [outer\n{label}]({outer}\n> "Type [literal](ghost.md)")'
    root = _repo(tmp_path / "repo", {"page.md": page, "icon.png": "present"})
    assert _report(root) == [
        f"page.md:{line}: missing: {target}" for line, target in expected
    ]


@pytest.mark.parametrize("title", ['""', "''", "()", '"Type [sample](ghost.md)"'])
def test_wrapped_link_reports_outer_destination_with_any_title(tmp_path, title):
    page = f"> [help](missing.md\n> {title})"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:1: missing: missing.md"]


def test_wrapped_title_keeps_source_spelling_and_neighboring_links(tmp_path):
    page = (
        "> [before](first.md) [help](<missing file.md>\n"
        '> "Literal [fake](ghost.md)") [after](last.md)'
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:1: missing: <missing file.md>",
        "page.md:1: missing: first.md",
        "page.md:2: missing: last.md",
    ]


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ('> [first](page.md\n> "a `") [second](lost.md\n> "b `")', [(2, "lost.md")]),
        (
            '> [outer\n> ![child](pic.png\n> "title")](\n> outer.md)',
            [(1, "outer.md"), (2, "pic.png")],
        ),
        (
            '> [existing](page&#46;md\n> "") [missing](absent&#46;md\n> "")',
            [(2, "absent&#46;md")],
        ),
    ],
)
def test_multiline_title_boundaries_and_resolved_destinations(tmp_path, page, expected):
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        f"page.md:{line}: missing: {target}" for line, target in expected
    ]


def test_wrapped_title_between_single_line_titles(tmp_path):
    page = '> [one](page.md "a `") [two](lost.md\n> "b `") [end](last.md "c `")'
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:1: missing: lost.md",
        "page.md:2: missing: last.md",
    ]


def test_ordinary_link_and_indented_multiline_example(tmp_path):
    page = (
        '    > [outer\n    > ![pic](fake.png)](fake.md\n    > "")\n\n[real](missing.md)'
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:5: missing: missing.md"]


def test_code_span_does_not_cross_a_blank_line(tmp_path):
    page = "A lone ` backtick.\n\n[gone](gone.md)\n\nThen `code`.\n"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:3: missing: gone.md"]


def test_fragment_on_a_markdown_named_directory_is_not_checked(tmp_path):
    root = _repo(
        tmp_path / "repo",
        {"page.md": "[a](notes.md#x)\n", "notes.md/inner.txt": "text\n"},
    )
    assert _report(root) == []


def test_untracked_target_is_missing(tmp_path):
    root = _repo(tmp_path / "repo", {"page.md": "[a](local.md)\n"})
    (root / "local.md").write_text("# Local\n", encoding="utf-8")
    assert _report(root) == ["page.md:1: missing: local.md"]


def test_deleted_tracked_target_is_missing(tmp_path):
    root = _repo(tmp_path / "repo", {"page.md": "[a](x.md)\n", "x.md": "# X\n"})
    (root / "x.md").unlink()
    assert _report(root) == ["page.md:1: missing: x.md"]


def test_path_above_repository_is_missing(tmp_path):
    root = _repo(tmp_path / "repo", {"page.md": "[a](../outside.md)\n"})
    (tmp_path / "outside.md").write_text("# Out\n", encoding="utf-8")
    assert _report(root) == ["page.md:1: missing: ../outside.md"]


@pytest.mark.parametrize("redirected_git_checkout", [False, True], indirect=True)
def test_redirected_git_checkout(redirected_git_checkout):
    root = redirected_git_checkout
    assert check_doc_links._tracked(root) == ["src/physical.py"]


def test_not_a_repository(tmp_path, capsys):
    assert check_doc_links.main(["--repo-root", str(tmp_path)]) == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1
    assert err[0].startswith("ERROR: `git ls-files -z` failed")


def test_git_cannot_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert check_doc_links.main(["--repo-root", str(tmp_path)]) == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1
    assert err[0].startswith("ERROR: could not run `git ls-files -z`")


def test_no_markdown_files(tmp_path, capsys):
    root = _repo(tmp_path / "repo", {"a.txt": "text\n"})
    assert check_doc_links.main(["--repo-root", str(root)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"ERROR: no tracked Markdown file found in {root}"
    ]


def test_non_utf8_file(tmp_path, capsys):
    root = _repo(tmp_path / "repo", {"bad.md": b"caf\xe9\n"})
    assert check_doc_links.main(["--repo-root", str(root)]) == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1
    assert err[0].startswith("ERROR: bad.md is not UTF-8")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_unreadable_file(tmp_path, capsys):
    root = _repo(tmp_path / "repo", {"a.md": "# A\n"})
    (root / "a.md").chmod(0)
    try:
        assert check_doc_links.main(["--repo-root", str(root)]) == 1
    finally:
        (root / "a.md").chmod(0o644)
    assert capsys.readouterr().err.splitlines() == [
        "ERROR: could not read a.md: Permission denied"
    ]


def test_clean_repository_passes(tmp_path, capsys):
    root = _repo(
        tmp_path / "repo", {"a.md": "# A\n\n[self](#a) [b](b.md#b)\n", "b.md": "# B\n"}
    )
    assert check_doc_links.main(["--repo-root", str(root)]) == 0
    assert (
        capsys.readouterr().out
        == "OK: 2 relative link(s) in 2 Markdown file(s) resolve.\n"
    )


def test_committed_repository_passes():
    assert check_doc_links.main([]) == 0


@pytest.mark.parametrize("prefix", ["", "!"])
@pytest.mark.parametrize("target", ["page.md", "missing.md"])
def test_escaped_quote_in_title_preserves_real_destination(tmp_path, prefix, target):
    page = prefix + rf'[help]({target} "type `\" [fake](ghost.md)`")'
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == (
        [] if target == "page.md" else ["page.md:1: missing: missing.md"]
    )


def test_indented_fence_before_raw_comment_preserves_hidden_link_and_anchor(tmp_path):
    page = (
        '    ~~~\n<details>\n<!-- draft\n\n[ghost](ghost.md) <a id="ghost"></a>\n\n'
        "-->\n</details>\n\n[jump](#ghost) [live](live.md)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:10: anchor: #ghost",
        "page.md:10: missing: live.md",
    ]


@pytest.mark.parametrize(
    "comment",
    [
        "Use ` here.\n<!-- ` [example](ghost.md) <a id='ghost'></a> -->",
        "<!-- start\n\n[example](ghost.md) <a id='ghost'></a>\n-->",
        "<!-- start\n\n~~~\n[example](ghost.md) <a id='ghost'></a>\n-->",
    ],
)
def test_raw_html_comment_hides_links_and_anchors(tmp_path, comment):
    page = f"<details>\n{comment}\n</details>\n\n[jump](#ghost) [real](missing.md)\n"
    root = _repo(tmp_path / "repo", {"page.md": page})
    link_line = page.count("\n")
    assert _report(root) == [
        f"page.md:{link_line}: anchor: #ghost",
        f"page.md:{link_line}: missing: missing.md",
    ]


def test_raw_html_comment_continues_outside_a_blockquote(tmp_path):
    page = (
        "> <details>\n> <!-- first\n\n"
        "--> [first](one.md) <!-- second\n\n~~~\n[example](ghost.md)\n-->\n"
        "[second](two.md)\n"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:4: missing: one.md", "page.md:9: missing: two.md"]


def test_raw_html_attribute_and_comment_terminator(tmp_path):
    page = (
        '<details title="<!-- literal">\n[visible](one.md)\n'
        "<!-- [example](ghost.md) --!> [visible](two.md)\n</details>\n"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:2: missing: one.md", "page.md:3: missing: two.md"]


def test_paragraph_after_raw_comment_closer_checks_escaped_backtick(tmp_path):
    page = (
        "<details>\n<!-- draft\n\nEnd <!-- -->\n"
        r"Type \` then [live](live.md) then `."
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:5: missing: live.md"]


@pytest.mark.parametrize(
    "literal",
    [
        '> <details\n> title="<!-- literal">',
        '<details title="value\n\n<!-- literal">',
        "<div>\n<script>\n\n<!-- literal\n\n</script>",
        "<details>\n~~~\n<!-- literal\n\n~~~",
        "<details>\n<!-- comment\n\nend --> `<!--`",
        '<details>\n<!-- comment\n\nend --> [title](page.md "<!--")',
    ],
)
def test_literal_comment_openers_leave_following_markdown_visible(tmp_path, literal):
    page = literal + "\n\n# Visible\n\n[heading](#visible) [live](live.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [f"page.md:{page.count(chr(10)) + 1}: missing: live.md"]


def test_raw_comment_closer_preserves_a_spaced_same_line_link(tmp_path):
    page = "<details>\n<!-- draft\n\n-->    [live](live.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:4: missing: live.md"]


@pytest.mark.parametrize(
    ("page", "line"),
    [
        ("<details>\n<!-- draft\n\n~~~\n--> [live](live.md)", 5),
        ("<!-- draft\n\n~~~\n-->\n~~~\n-->\n\n[live](live.md)", 8),
        ("<!-- draft -->   [live](live.md)", 1),
        (
            '<details>\n<!-- draft\n\n--> [guide](page.md "<!--\ncontinued") [live](live.md)',
            5,
        ),
        ("<div>\n<script\n\n>\n<!-- literal\n</script>\n\n[live](live.md)", 8),
    ],
)
def test_visible_link_at_raw_comment_boundaries(tmp_path, page, line):
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [f"page.md:{line}: missing: live.md"]


def test_indented_comment_preserves_same_line_link_and_anchor(tmp_path):
    page = '   <!-- x -->   [live](live.md) <a id="live"></a>\n\n[jump](#live)'
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:1: missing: live.md"]


@pytest.mark.parametrize("literal", ['[guide](page.md "<!--")', r"\<!--", "`<!--`"])
def test_standalone_comment_closer_resumes_markdown(tmp_path, literal):
    page = f"<!-- a --> {literal} [live](live.md)\n\n# After\n[after](after.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:1: missing: live.md",
        "page.md:4: missing: after.md",
    ]


def test_script_inside_protected_comment_does_not_hide_next_comment(tmp_path):
    page = (
        "<details>\n<!-- first\n~~~\n-->\n<script>\n~~~\n--> [visible](live.md)\n"
        "<!-- second [example](ghost.md) -->\n</details>"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:7: missing: live.md"]


@pytest.mark.parametrize(
    "context",
    ["<script>\n<!-- literal\n</script>", '<span title="\n<!-- literal">'],
)
def test_raw_closer_preserves_visible_html_context(tmp_path, context):
    page = f"<div>\n<!-- x --> {context}\n\n[live](live.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [f"page.md:{page.count(chr(10)) + 1}: missing: live.md"]


def test_literal_opener_in_script_text_on_closing_line_preserves_later_link(tmp_path):
    page = '<details>\n<!-- x --> <script>const marker = "<!--";</script>\n</details>\n\n[live](live.md)'
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:5: missing: live.md"]


def test_closing_line_prose_preserves_following_indented_code(tmp_path):
    page = '<!-- x --> [live](live.md)\n    [example](ghost.md) <a id="ghost"></a>\n\n[jump](#ghost)'
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:1: missing: live.md", "page.md:4: anchor: #ghost"]


def test_script_comment_scan_preserves_literal_opener_in_link_destination(tmp_path):
    page = "<!-- a --> [go](foo<!--bar)\n\n[after](after.md)"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:1: missing: foo<!--bar",
        "page.md:3: missing: after.md",
    ]


def test_two_scripts_on_a_boundary_line_preserve_later_link(tmp_path):
    page = (
        "<div>\n<!-- x --> <script>\n\n</script><script>\n"
        "<!-- legacy script comment\n</script>\n</div>\n\n[live](live.md)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:9: missing: live.md"]


def test_fence_cannot_hide_end_of_script_from_comment_scan(tmp_path):
    page = (
        "<div>\n<!-- x --> <script>\n~~~\n0;\n</script>\n~~~\n"
        '<!-- [example](ghost.md) <a id="ghost"></a> -->\n</div>\n\n'
        "[jump](#ghost) [live](live.md)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:10: anchor: #ghost",
        "page.md:10: missing: live.md",
    ]


def test_split_script_end_tag_preserves_following_comment(tmp_path):
    page = (
        '<div>\n<script>\n</script\n\n>\n<!-- [example](ghost.md) <a id="ghost"></a> -->\n'
        "</div>\n\n[jump](#ghost) [live](live.md)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:9: anchor: #ghost", "page.md:9: missing: live.md"]


def test_short_attribute_closer_and_comment_at_raw_block_boundary(tmp_path):
    page = (
        '<div>\n<span title="' + "x" * 120 + '\n"> <!-- [hidden](hidden.md) -->\n'
        "\n<!-- [other](other.md) -->\n\n[live](live.md)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:7: missing: live.md"]


def test_short_script_start_tag_completion_before_masked_fence(tmp_path):
    page = (
        '<div>\n<script title="text\n">\n~~~\n</script>\n~~~\n'
        "<!-- [hidden](hidden.md) -->\n</div>\n\n[live](live.md)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:10: missing: live.md"]


def test_split_script_end_tag_inside_balanced_fence(tmp_path):
    page = (
        '<div>\n<script>\nconst message = "hello world";\n~~~\n</script\n> <!--\n~~~\n'
        "</div>\n\n[jump](#absent) [live](live.md)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:10: anchor: #absent",
        "page.md:10: missing: live.md",
    ]


def test_unmatched_fence_in_comment_does_not_hide_the_next_comment(tmp_path):
    page = (
        "<div>\n<!-- first\n~~~\n-->\n"
        '<!-- [ghost](ghost.md) <a id="ghost"></a> -->\n</div>\n\n'
        "[visible](#ghost)"
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:8: anchor: #ghost"]
