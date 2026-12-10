# Package metadata for the first hmcpctl release on PyPI

Issue #2181 prepares the library and application for discovery and installation.
The README is the distribution's Markdown long description. It also guides people using
GitHub before the first published project release.

## Package and installation contract

- Identify hmcpctl contributors (the identity in LICENSE). Describe the Python library,
  CLI and MCP server for IBM HMC. Include search keywords and Trove classifiers for
  development status, typing, system administration, and CI-supported Python 3.11–3.15.
  Keep MIT as the SPDX expression with its license file.
- Keep the existing project URLs. Link Documentation to the docs index, Changelog to
  CHANGELOG.md, and Issues to the project's issue tracker.
- Until the first project release on PyPI, direct readers to the tagged source.
  Identify which commands apply once that release is published. Bare pip installs the
  library. The app extra installs the CLI and MCP server via pip or uv tool.
- In the published README, use canonical repository URLs as defined by
  [ADR 0415](../../adr/0415-canonical-readme-links-for-pypi.md).
  Ordinary documentation sources keep their relative paths.
- Existing metadata and pointer tests cover the checked-out source. A test using
  the existing wheel fixture also checks the installed metadata headers and UTF-8
  Markdown description against the source. No new runtime dependency is needed.

## Failure model

- Actors and deployments — library consumers, CLI/MCP users and index readers, with or
  without a local checkout. CI builds the wheel locally.
- Invariants and assets — index commands must be qualified until publication. The wheel must
  carry the approved discovery metadata, and the embedded README must link to the intended paths
  and sections when viewed outside GitHub.
- Accepted failure classes — older releases can link to newer main-branch documentation.
  GitHub or PyPI outages are outside the local validation environment.
- Covered elsewhere — release credentials, placeholder and publication are owned by #1487.
  Dependency separation is covered by existing core-only and app smoke tests.

## Success

Source metadata, wheel headers and README content agree. Validate the actual built wheel,
check README canonical paths and fragments against the checkout, and run the repository's
verification and prek gates. Validation uses local artifacts and needs no release account.
