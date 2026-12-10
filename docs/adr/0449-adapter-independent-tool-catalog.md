# ADR 0449 — Adapter-independent tool catalog

## Status

Accepted.

## Context

Capabilities, legacy access-policy generation and CLI hold handling need the same security
records as MCP. The catalog formerly built those records by importing the tool adapters.
Accessing it from the CLI therefore loaded FastMCP registry wiring and concrete handlers.
[ADR 0444](0444-core-tool-security-metadata.md) made the types independent of FastMCP.

## Decision

Own the immutable security records in `hmcpctl.tool_catalog`. The CLI and MCP both read
these records. The MCP adapter layer still owns function collection, registration, primary
exposure, annotation rendering and authorization wrapping. The shared hold predicate uses
the same catalog records and call-context exemptions in both applications.

This supersedes the declaration and index ownership in
[ADR 0035](0035-enforceable-tool-security-metadata.md). The adapter checks the declared
selectors against the handler signature, including automatically recognized argument names,
requiredness and explicitly named nested fields, using the identity-name table for
recognized identifiers. The catalog checks connection and selector identifier syntax. It compares shapes independently of
ordering and uses the original tuple for authorization. A missing classification or
contradictory binding stops composition. The neutral index checks the record itself and
rejects duplicate tool names and operation identities. MCP checks duplicate handler claims
before registration or a policy ceiling can hide them. A collector rejects a repeated
name before projecting its registration claims into a mapping. The escape hatch retains
its import-time signature check and its two existing registration gates.

## Consequences

A tool contributor adds one classification record and binds the adapter handler to it. A
rename or a change to a security-relevant parameter needs the corresponding catalog update.
Capabilities and policy generation can read the full catalog before an MCP app exists.

## Considered & rejected

- Keep the collector-backed catalog. verified: base `c5621200c7a3b8a46a4fe965fd54d77a6438e566`
  checked callable-derived declarations before policy filtering. A fresh Python process
  importing `hmcpctl.cli` loaded 54 registry and adapter modules there.
- Keep decorator declarations and copy records into a second table. judgment: authors would
  have to synchronize manually authored records, or take on generation for the CLI.
- Import the adapter catalog lazily inside each CLI reader. verified: the import in
  `cli_commands/config.py` at base `c5621200c7a3b8a46a4fe965fd54d77a6438e566` already waits
  until policy generation, and `server_tools/catalog.py` still imports concrete adapters then.
