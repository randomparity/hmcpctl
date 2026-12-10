# ADR 0442: Curated operation dictionaries

## Status

Accepted for [#2184](https://github.com/randomparity/hmcpctl/issues/2184).

## Context

Library callers use string keys to read operation results. The MCP and CLI
surfaces already present those dictionaries. Several results contain nested
HMC resources whose fields depend on firmware. PCM metric data consists
entirely of such a document.

## Decision

Describe the keys written by the operations named in #2184 with
`TypedDict`. Keep the existing producers and ordinary dictionary values.
Distinguish optional keys from required keys that can hold `None`. Model
the metric document as an open JSON object. Keep the resource fields copied
by sharing changes and describe the fields that operation supplies.

## Consequences

Callers can inspect the result contracts at the operation modules. The six
exports of the stable facade continue to follow ADR 0118. Type information
adds no parsing or validation step.

## Considered & rejected

- Frozen dataclasses. Judgment: changing how callers look up keys and
  serialize results would impose a migration for a typing change.
