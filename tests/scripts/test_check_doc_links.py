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
        pytest.param("[a](/docs/x.md)", "[a](/docs/y.md)", "y.md", id="rooted"),
        pytest.param("[a](#top)", "[a](#bottom)", "#bottom", id="self-fragment"),
        pytest.param("[a](<x.md>)", "[a](<y.md>)", "y.md", id="angle"),
        pytest.param('[a](x.md "t")', '[a](y.md "t")', "y.md", id="title"),
        pytest.param(
            "[a]: x.md\n[b]: y.md",
            "See [a] and [b].",
            "y.md",
            id="reference-definition",
        ),
        pytest.param(
            "[a](x.md?plain=1)", "[a](y.md?plain=1)", "y.md?plain=1", id="query"
        ),
        pytest.param("[a](sp%20ace.md)", "[a](no%20pe.md)", "no pe.md", id="percent"),
        pytest.param(
            "[a](#caf%C3%A9)", "[a](#caf%C3%A8)", "#caf%C3%A8", id="percent-fragment"
        ),
        pytest.param("![a](img.png)", "![a](gone.png)", "gone.png", id="image"),
        pytest.param(
            "[wrapped\ntext](x.md)", "[wrapped\ntext](y.md)", "y.md", id="wrapped"
        ),
        pytest.param("[a](../docs/)", "[a](../nodir/)", "../nodir", id="directory"),
        pytest.param("[a](../)", "[a](../../)", "../..", id="repository-root"),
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


@pytest.mark.parametrize("literal", ["<!--", "A lone `", "~~~"])
def test_literal_delimiter_cannot_hide_the_following_link(tmp_path, literal):
    page = f"    {literal}\n[real](missing.md) ` -->\n"
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:2: missing: missing.md"]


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


def test_html_anchor_example_in_link_title_cannot_resolve_fragment(tmp_path):
    page = """[help](page.md "Type `<a id='ghost'></a>`")

[jump](#ghost)"""
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:3: anchor: #ghost"]


@pytest.mark.parametrize("outer", ["page.md", "missing.md"])
def test_wrapped_quote_link_title_contains_a_literal_link(tmp_path, outer):
    page = f'> [help]({outer}\n> "Type `[example](ghost.md)`")'
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == (
        [] if outer == "page.md" else ["page.md:1: missing: missing.md"]
    )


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


def test_wrapped_title_reports_normalized_destination_and_neighboring_links(tmp_path):
    page = (
        "> [before](first.md) [help](<missing file.md>\n"
        '> "Literal [fake](ghost.md)") [after](last.md)'
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == [
        "page.md:1: missing: first.md",
        "page.md:1: missing: missing file.md",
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
            [(2, "absent.md")],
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


def test_paragraph_after_raw_comment_closer_checks_escaped_backtick(tmp_path):
    page = (
        "<details>\n<!-- draft\n\nEnd <!-- -->\n"
        r"Type \` then [live](live.md) then `."
    )
    root = _repo(tmp_path / "repo", {"page.md": page})
    assert _report(root) == ["page.md:5: missing: live.md"]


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


def test_tracked_paths_and_native_ignore_rules(tmp_path):
    root = _repo(
        tmp_path / "repo",
        {
            "[x].md": "# X\n\n[one](dir/) [two](local/) [three](file.txt#example)",
            "dir/child": "",
            "file.txt": "",
            ".hidden/ignored.md": "[hidden](/missing.md)",
            ".gitignore": ".hidden/\n",
        },
    )
    _git(root, "add", "--force", ".hidden/ignored.md")
    (root / "local").mkdir()
    (root / "x.md").write_text("[untracked](ghost.md)")
    (root / ".lycheeignore").write_text(".*")
    (root / "lychee.toml").write_text("invalid TOML")
    assert _report(root) == [
        ".hidden/ignored.md:1: missing: ../missing.md",
        "[x].md:3: missing: local",
    ]


def test_rendered_reference_and_repeated_links_use_source_lines(tmp_path):
    root = _repo(
        tmp_path / "repo",
        {
            "page.md": '[a]: page.md "Type `"\n[b]: absent.md "Another `"\n[unused]: ghost.md\n'
            "\nRead [a] and [b].\nAgain [b]."
        },
    )
    assert _report(root) == [
        "page.md:5: missing: absent.md",
        "page.md:6: missing: absent.md",
    ]


def test_local_file_uri_and_remote_authority(tmp_path):
    root = tmp_path / "repo"
    root = _repo(
        root,
        {
            "page.md": f"[local]({(root / 'local.md').as_uri()}#a)\n"
            "[remote](file://server/file.md) [network](//server/dir)"
        },
    )
    (root / "local.md").write_text("# A")
    assert _report(root) == ["page.md:1: missing: local.md#a"]


def test_fragment_reads_worktree_and_retains_each_source_location(tmp_path):
    root = _repo(
        tmp_path / "repo",
        {
            "dir/page.md": "[one](/target.md#new)\n[two](/target.md#old) [three](/target.md#old)",
            "target.md": "# Old",
        },
    )
    (root / "target.md").write_text("# New")
    assert _report(root) == ["dir/page.md:2: anchor: ../target.md#old"] * 2


def test_native_heading_fragments_and_duplicate_suffix(tmp_path):
    root = _repo(
        tmp_path / "repo",
        {
            "guide.md": "# Plain Title\n\n> # Quoted\n\n- # Listed\n\n# Repeat\n\n# Repeat\n",
            "page.md": "[plain](guide.md#plain-title) [quote](guide.md#quoted) "
            "[list](guide.md#listed) [second](guide.md#repeat-1)"
            "\n[missing](guide.md#absent)",
        },
    )
    assert _report(root) == ["page.md:2: anchor: guide.md#absent"]


def test_missing_lychee_executable_reports_setup(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path / "repo", {"page.md": "[link](#missing)"})
    monkeypatch.setattr(check_doc_links.sys, "executable", str(tmp_path / "python"))
    assert check_doc_links.main(["--repo-root", str(root)]) == 1
    assert "run `just setup`" in capsys.readouterr().err


def test_git_inventory_preserves_filename_bytes(tmp_path):
    root = _repo(tmp_path / "repo", {"a.md": "# A"})
    name = os.fsdecode(b"note-\xff.txt")
    # Store raw path bytes in the index even on filesystems requiring UTF-8.
    blob = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", ":a.md"], text=True
    ).strip()
    _git(root, "update-index", "--add", "--cacheinfo", "100644", blob, name)
    assert name in check_doc_links._tracked(root)
    assert "note-\ufffd.txt" not in check_doc_links._tracked(root)


def test_diagnostic_stays_on_one_physical_line(tmp_path, capsys):
    root = _repo(tmp_path / "repo", {"a.md": "[missing](notes%0Afinal.md)"})
    assert check_doc_links.main(["--repo-root", str(root)]) == 1
    assert capsys.readouterr().err.splitlines() == [r"a.md:1: missing: notes\nfinal.md"]


def test_parse_error_retains_other_diagnostics_in_the_batch(tmp_path):
    root = _repo(
        tmp_path / "repo",
        {
            "a.md": "[placeholder]()\n[broken](missing.md)\n",
            "b.md": "[target](a.md#absent)",
        },
    )
    assert _report(root) == [
        "a.md:1: invalid link destination",
        "a.md:2: missing: missing.md",
        "b.md:1: anchor: a.md#absent",
    ]


def test_localhost_file_authority_uses_native_local_membership(tmp_path):
    root = tmp_path / "repo"
    path = (root / "guide.md").as_posix()
    root = _repo(
        root,
        {
            "guide.md": "# Guide",
            "page.md": f"[a](//localhost{path}#guide) [b](file://localhost{path}#absent)",
        },
    )
    assert _report(root) == ["page.md:1: anchor: guide.md#absent"]
