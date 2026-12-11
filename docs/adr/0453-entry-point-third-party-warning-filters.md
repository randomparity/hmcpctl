# ADR 0453: Entry points silence named third-party import warnings

## Status

Accepted

## Context

With `cryptography` 51, importing `asyncssh` 2.24.2 emits
`CryptographyDeprecationWarning: DSA is deprecated` warnings from modules under
`asyncssh.crypto`; the count varies with the Python version. The class subclasses `UserWarning`, so default filters print the
warnings on every `hmcpctl` invocation and server start. `cryptography` reaches users through
`asyncssh`'s range, so a fresh install sees them independently of this repository's lock
(issue #2252). The warnings fire at import, before ADR 0106's serve bootstrap can route
them. ADR 0106 and ADR 0040 keep process-global state out of import and `create_mcp`.

## Decision

`hmcpctl._dependency_warnings.silence_dependency_import_warnings()` installs one
`ignore` filter matching the message `DSA is deprecated`, the category `UserWarning` and
modules matching `asyncssh\.crypto\.`. `hmcpctl.main()` calls it before the deferred CLI
import. `scripts/smoke_mcp.py` and `scripts/smoke_cli_groups.py` call it before importing the
server or CLI, and test children that stand in for the CLI process call it first. Library
import and `create_mcp` do not call it. The pytest configuration carries the same filter
because the test process owns its warning state.

The filter names `UserWarning` because `cryptography` is not a direct dependency
(`tests/test_supply_chain.py`), so package code cannot import its warning class. The message
and module patterns keep every other warning visible, including other `cryptography`
deprecations from `asyncssh`.

An application entry point may add a filter of this shape for another named third-party
import-time warning: exact message, emitting module, and a recorded removal condition.

## Consequences

CLI and smoke stderr carry no DSA deprecation warning. Library consumers see the warnings
until they filter them; a subprocess test asserts that importing `hmcpctl.server` and calling
`create_mcp` leave a DSA warning raised afterwards visible. Another asserts bare `import asyncssh` still emits the
warning; it fails when an `asyncssh` release stops touching the DSA types at import. Then
raise the `asyncssh` floor to that release and remove this filter, its call sites, the pytest
entry and the tests that expect the warning.

## Considered & rejected

- **Raise the `asyncssh` floor to a fixed release.** verified: no released `asyncssh` stops
  touching the DSA types at import; 2.24.2 is current in the lock.
- **Install the filter at package import or in `create_mcp`.** verified: ADR 0106 and ADR 0040
  reserve global warning and logging state for the process owner.
- **Import `CryptographyDeprecationWarning` for the category.** verified:
  `test_direct_third_party_imports_are_declared` rejects an import of an undeclared
  distribution, and adding `cryptography` as a direct dependency widens ADR 0068's set for a
  warning class.
- **Keep the dev pin at `cryptography` 50.** verified: installed users already resolve 51.
