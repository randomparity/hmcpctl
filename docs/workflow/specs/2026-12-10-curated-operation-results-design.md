# Curated operation result types

## Problem

The thirteen operations named in #2184 expose an opaque dictionary annotation.
The return statements already determine which keys consumers can rely on.

## Design

Use [ADR 0442](../../adr/0442-curated-operation-dictionaries.md) for the
twelve curated results. Declare each shape beside its producer. Reuse the
change shape for the corresponding move endpoint when the endpoint extends
that result. Memory and processor values follow the rendered dictionaries.
Processor inventory retains raw leaves. Boot order retains the raw partition
name and the existing optional strings. Template deployment always includes the job,
stamp result and warnings. Both the job and stamp result can be null.

Sharing supplies completion and verification fields in addition to the
copied resource. Preserve unknown resource keys and conditional pool evidence.
Both PCM preference operations return sparse dictionaries containing the five
monitor settings and EnergyMonitoringCapable. Recognized empty XML elements
carry an empty string. The metric operation returns the downloaded JSON object
with its original keys and nested values, or an empty object on the existing
absence paths. Keep the error translation and exception propagation unchanged.

Keep ownership, CLI and MCP presentation, and the facade contract in place.
Direct consumers needing annotation updates retain their existing output.
The optional jobs alias and per-firmware schemas remain outside this issue.

## Success

The twelve annotated return types identify their guaranteed and optional
keys, while the metric type permits arbitrary JSON object keys. Runtime
callers still receive the same keys, values, and JSON representation. A
mocked HMC boundary suffices to verify these contracts.

## Failure model

- Actors and deployments include Python library callers and the existing MCP
  and CLI clients on Python 3.11 through 3.15.
- Invariants include dictionary access, serialized output, sparse values,
  resource extras and existing error/empty outcomes.
- Accepted failure classes include unknown individual firmware fields.
  Callers already interpret those fields according to their firmware.
- Existing operation and client tests own admission, submission and error
  behavior. The independent facade export test owns ADR 0118.
