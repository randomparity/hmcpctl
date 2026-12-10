# ADR 0415 — Use canonical repository links in the PyPI description

## Status

Accepted (2026-12-10) for issue #2181. Supersedes
[ADR 0251](0251-readme-links-resolve-per-revision.md).

## Context

PyPI displays the README embedded in the distribution as the project description.
Relative repository links, including the tool reference, lack a repository base there.

## Decision

Link from the README to repository files using the canonical GitHub
`https://github.com/randomparity/hmcpctl/blob/main/` prefix, preserving path and fragment.
Use the same README for GitHub and package metadata.

## Consequences

Package-index readers can open documentation, licenses and policies without a checkout.
A reader at an older tag follows the current documentation. To read the matching revision,
browse the tag's repository tree. Renaming a linked file or heading requires updating the README.

## Considered & rejected

- **Relative paths.** Verified: ADR 0251 records that these links need a checkout or repository
  viewer to resolve them.
- **Hosted documentation.** Judgment: hosting and publishing another site adds a dependency
  when the target files are already available on GitHub.
- **Rewrite links during the build.** Judgment: per-release links would add build machinery
  and separate the installed long description from the reviewed README.
