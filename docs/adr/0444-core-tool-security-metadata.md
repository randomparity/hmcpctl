# ADR 0444: Core tool security metadata

## Status

Accepted for [#2186](https://github.com/randomparity/hmcpctl/issues/2186).

## Context

The MCP registry defines the records and effect and target vocabularies used by
authorization. Importing that registry requires the app extra.

## Decision

Place the two frozen records, literal types, derived value sets and authorization
callback type in `hmcpctl.tool_security`, which uses the standard library.
Authorization, application adapters and tooling import these definitions from that
module. The registry keeps selector derivation, classification validation, FastMCP
registration and MCP annotation construction.

## Consequences

Core installations can inspect and evaluate authorization metadata. Internal callers
that imported the definitions from the registry move to the new owner. The stable
six-name facade remains governed by ADR 0118.

## Considered & rejected

- Keep the registry as owner. verified: at commit 4b7fccb9, the top-level imports
  in `src/hmcpctl/tool_registry.py` load FastMCP and MCP before defining the records.
- Put the definitions inside the policy package. judgment: these records describe
  a tool before any policy evaluates it. A peer module expresses that shared ownership.
