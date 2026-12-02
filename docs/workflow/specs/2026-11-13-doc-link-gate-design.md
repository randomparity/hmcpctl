# Relative Markdown link and anchor gate (#1972, #2050)

## Problem

A document can link to a deleted file, an untracked local file, or a heading absent
from its target. The gate checks what a contributor would publish from the worktree.

## Design

Run `just setup` to install the pinned development tool `lychee-bin` in the project
environment. Run `just doc-links` to check the current worktree. The same recipe
runs through `just static` and the all-files prek hook.

The checker obtains its inventory with `git ls-files -z`. It reads existing,
tracked UTF-8 Markdown files from disk, including hidden files and unstaged edits.
A local destination can resolve to an existing tracked file or a directory with
an existing tracked descendant. The repository root qualifies as a directory.
A tracked symlink must refer to another tracked path in the worktree.

Lychee owns Markdown and HTML link extraction, source spans, and anchor matching.
An image, rendered reference, or inline link receives the line of its use. Unused
reference definitions contribute no links. Code examples and raw HTML follow
Lychee's native Markdown behavior, including comment and fence boundaries.

The first offline pass collects URLs and source spans with all destinations
excluded from access. The wrapper resolves root-relative URLs from the repository
root and checks the resulting paths against the Git inventory. Hostless file
URIs follow the same rule. Lychee normalizes a `localhost` file authority to a
local path, including in scheme-relative URLs. Other network authorities and
other schemes are skipped.
The second offline pass checks distinct fragments on tracked Markdown files
with Lychee, then maps failures back to every original source location. Links to
directories and non-Markdown files require only the path to exist in the inventory.
The gate uses an empty configuration and a temporary working directory so a
checkout's Lychee configuration and local ignore file cannot suppress findings.

## Failure model

A missing local destination produces `source:line: missing: target`. A missing
Markdown fragment produces `source:line: anchor: target`. Diagnostics use a
normalized path relative to the source, include query and fragment when present,
and preserve repeated occurrences. An unparseable destination is reported on
its source line alongside broken links from the rest of the batch. For example, a relative and a root-relative
link to the same destination can produce the same target spelling.

Missing dependencies, unreadable input, failed Git queries, and incomplete tool
results fail the gate. A successful run reports the number of local link
occurrences and tracked Markdown sources. Development and CI runs require no
network access for the checker after setup.

## Verification

The script tests exercise the real binary in temporary Git worktrees. They cover
tracked and untracked paths, root-relative links, hidden files, directory links,
source lines, duplicate references, fragments, code examples, multiline titles,
and native raw HTML comments. The repository scan exercises the same entry point
as the hook.
