# ADR 0447 — Shared partition boot-mode vocabulary

## Status

Accepted

## Context

Partition creation records and PowerOn job requests use the same five firmware
boot modes. Importing the creation settings previously loaded job requests to
obtain their literal type and membership set.

## Decision

Define `BootMode` and `BOOT_MODES` in `hmcpctl.documents.boot`. Derive the
set from the literal. Creation, job serialization, CLI and MCP consumers use
that owner. This supersedes the boot-mode ownership clause in
[ADR 0161](0161-lpar-poweron-activation-parameters.md). Each operation keeps
its own defaults and validation.

## Consequences

Domain callers using the former jobs imports must switch to the documents
module. [ADR 0118](0118-core-library-facade.md) continues to govern the stable facade.

## Considered & rejected

- **Re-export the names from jobs.** Judgment: a second supported spelling
  would obscure which layer owns the vocabulary.
- **Duplicate the literal in creation settings.** Judgment: the two schemas
  could then diverge when a mode changes.
