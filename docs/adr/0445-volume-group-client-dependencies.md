# ADR 0445: Share storage mapping identity below the volume-group client

## Status

Accepted.

## Context

Volume-group observation and storage-mapping deletion both identify a parsed
VirtualSCSIMapping by its adapter and target device names (ADR 0168).
The storage client invokes the lifecycle code. The lifecycle imported the
storage client inside a function to compute this identity.

## Decision

Place the identity function in `hmcpctl.documents.storage` alongside the
other parsed storage identities. Both callers use that function. Express
the lifecycle's guarded reads and writes in the client contracts module.

## Consequences

Volume-group observations no longer load the storage mixin. Existing callers
can still import the function that the mixin uses for deletion from its module.

## Considered & rejected

- Keeping the local import (verified) loads the storage client during mapping observation.
- Passing the function as a callback (judgment) adds a parameter to supply one fixed rule.
- Duplicating the rule (judgment) risks disagreement between observation and deletion.
