# Install hint for a core-only CLI launch

Issue [#2183](https://github.com/randomparity/hmcpctl/issues/2183) changes what a
core-only wheel user sees when starting the installed CLI. The wheel provides
the console script and module entry point. Each currently fails during the
deferred CLI import when the app dependencies are missing.

## Startup behavior

The CLI starts through `hmcpctl.main()` in both forms. Guard its deferred CLI
import. When `ModuleNotFoundError.name` is exactly `typer`, `rich`,
`fastmcp`, `mcp`, `mcp_types`, or `uvicorn`, print one installation hint to
stderr naming `pip install "hmcpctl[app]"` and exit with status 2. For any
other missing name, including a dotted child or an unspecified name, re-raise
the original error. Application execution takes place after the import guard.

The import owner and both callers stay in place. The alternative of checking
each extra before importing the CLI adds a second availability probe and could
reject a launch before it reaches an import it actually needs. Handling errors
in the individual entry points would duplicate the policy that ADR 0128
centralizes. The issue already fixes the failure contract and the owner, so
this design records the local implementation choice.

## Failure model

- Core-only users can start either entry point and receive the same hint and
  exit status. Application users reach the existing command tree.
- Unknown missing modules retain their original exception and traceback.
  An error from executing the app follows its original handling.
- The hint describes the extra a caller needs to install. Inspecting partially
  installed packages or repairing the user's environment stays outside startup.

## Validation

Exercise all six names, unrelated, dotted and unspecified names, and errors after a
successful import. Retain the existing app-installed launch equivalence tests.
Extend the existing release wheel smoke check to launch both paths in its
fresh library environment, confirm all six names are absent, and verify exit
status, empty stdout and one stderr hint. Run both repository shipping gates.

## Global constraints

- Python floor 3.11. Hosted wheel smoke runs on amd64 Python 3.11–3.15.
- Use the current standard library and existing packaging tools.
- Keep `__main__.py` as one delegation per ADR 0128.
- Startup latency and lazy version import belong to #2187.
