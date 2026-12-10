# Authorization metadata in the core wheel

## Problem

A consumer importing authorization policy from the core wheel reaches FastMCP through
the registry. [Issue #2186](https://github.com/randomparity/hmcpctl/issues/2186)
identifies four affected modules.

## Scope

Move the effect and target literals, their value sets, both frozen metadata records and
the authorization callback alias into `hmcpctl.tool_security`. Its implementation uses
the standard library. Registration, validation, annotation generation and the security
catalog retain their current owners. The registry references the metadata module by name.
Migrate direct application, script and test imports and qualified uses. Remove former
registry names. See [ADR 0444](../../adr/0444-core-tool-security-metadata.md).

### Failure model

- Actors and deployments — core-wheel library consumers and CLI/MCP app installations.
- Invariants and assets — selector paths, grant and denial decisions, and one shared
  record type. Hand-built records default to non-exhaustive targets.
- Accepted failure classes — none.
- Covered elsewhere — catalog dependency separation belongs to #2216 under #2188.
  ADRs 0035 and 0039 govern metadata classification and target authorization.

## Success

The installed core wheel imports access_policy, connection_scope, dispatch_scope and
target_scope without the app extra. Registry and consumers use the same records and
callback type. Tool names, annotations, metadata, selector paths, and grant decisions
retain their existing behavior.

## Validation

- Mode: focused-test. Extend the existing CI library-wheel smoke to import the four
  named authorization modules. Run the probe with an isolated interpreter against a
  freshly installed core wheel. Before extraction it fails importing FastMCP. After
  extraction imports succeed with FastMCP and MCP absent.
- Mode: focused-test. Exercise registration and selector construction with the canonical
  records in the existing registry/security tests. Importing from the new owner fails
  before extraction. Run the focused registry, authorization, catalog and script tests.
  Check the shared callable alias and metadata identity at their consumers, alongside
  existing default, grant, denial and registration assertions.
- Run `just verify` and `uv run --no-sync prek run --all-files`.
