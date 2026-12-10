# ADR 0450: Consumer domain leaf exports

## Status

Accepted (2026-12-10)

## Context

The Python library guide directs consumers to the module that owns an operation.
A leaf without `__all__` exposes its non-private imports during a star import.
For example, the capacity module imports client and typing names alongside its
capacity functions. The kdive integration also consumes operation-owned results.

## Decision

Declare a literal `__all__` list in each inventoried consumer leaf. Select
domain actions from documented Python imports and direct production CLI or MCP
callers. Include the local input, result and error types exposed by those actions.
Keep imported dependencies accessible through their existing explicit bindings.
The five named error, configuration, job and snapshot modules declare their own
domain contracts. A package initializer keeps its existing aggregation behavior.

Domain exports are pre-release. [ADR 0118](0118-core-library-facade.md) continues
to define the stable facade.

## Consequences

A star import selects the leaf's declared names. Authors adding a consumer action
or changing its public types can update that leaf and its focused import checks.
Existing explicit imports retain their object identities.

## Considered & rejected

- **Generate exports from all local definitions.** judgment: a local validator
  or journal helper can have a public-looking name while serving internal callers.
- **Publish an operation catalog in the stable facade.** verified: ADR 0118
  assigns that facade a six-name connection contract.
