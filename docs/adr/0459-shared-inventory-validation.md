# ADR 0459: Validate shared inventory before filtering

## Status

Accepted (2026-12-13) for [#2282](https://github.com/randomparity/hmcpctl/issues/2282).

## Context

A missing grouped VIOS response can look like a successful inventory with no
mounted images. Media deletion, upload checks, network creation and provisioning
also read the underlying lists used by the Python, MCP and CLI interfaces.
The [facade contract](../workflow/specs/2026-12-11-core-facade-contract-design.md)
requires verified observations and preserves successful application formats.

## Decision

Validate volume group, optical media, optical mapping and virtual switch responses
in their shared readers, before reduction loses XML placement and before client
filtering or output limits. An incomplete response cannot establish absence.
Use existing errors when the scope or collection cannot be verified. Retain
the distinction between missing disk inventory and an explicitly empty collection.

Omit verified adapter-only rows described by [ADR 0168](0168-vscsi-mapping-adapter-target-identity.md)
and unloaded optical devices described by [ADR 0317](0317-optical-media-load-through-viosvrcmd.md)
from optical results. Reject malformed or conflicting evidence. The general
storage mapping listing keeps its existing treatment of unidentified rows.

## Consequences

An incomplete read that previously yielded an empty or partial result can now
stop a CLI command, MCP tool or dependent operation. Existing policies for
writes, authorization and recovery remain in force. The application serializers
keep their successful output formats. The library projects frozen records from
the same checked observations. Neither interface reserves a resource against
changes after a read.

## Considered & rejected

- **Keep the existing readers unchanged.** verified: at `76a471137`,
  `src/hmcpctl/client/client_optical_media.py:349–414` returns an empty list for
  missing data and filters malformed mappings before checking their identity.
- **Validate only inside a private Python adapter.** judgment: duplicating the
  inventory policy leaves application consumers with a different answer about
  whether an image is attached. Shared validation justifies the wider test surface.
