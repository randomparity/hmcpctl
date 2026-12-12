# Discover the consumer core and report hardware history

## Problem

Issue #2263 brings both interfaces into line with the 45 operations in
[ADR 0454](../../adr/0454-consumer-driven-release-verification.md).
The old eleven-tool listing omits required primitives. CLI callers cannot tell
when they are using an operation outside the release contract.

## Scope and success

- Keep one immutable set of operation IDs with the shared tool classifications.
  Test it against the accepted ADR table. This works in a wheel without Git,
  repository documentation or a change to the packaged history schema.
- Replace the hand-picked primary names with the tools whose registered
  operation belongs to that set. Default discovery lists precisely the permitted
  core tools. The registered catalog retains its full policy-filtered membership
  and marks the same tiers. See the amendments to
  [ADR 0189](../../adr/0189-logical-lpar-catalog-and-delegated-authorization.md)
  and [ADR 0330](../../adr/0330-default-listing-is-the-primary-catalog.md).
- Preserve named calls, search, invocation and their existing restrictions.
  Update instructions and generated references. Listing-only clients lose
  access to unlisted workflow and gateway tools through discovery.
- At CLI invocation use the existing command mirror and tool registry. Emit one
  plain stderr warning for a mapped non-core invocation, including the operation
  ID and its packaged label. Show `never-on-hardware`, `hardware-verified` with
  last observation dates, or `verified-at-vX.Y.Z` with its release tag.
  Retain stdout and command behavior, including JSON output. The operator chose
  silence for core operations and the 12 commands without a mirror on 2026-12-12.
  Help and parsing errors do not enter the invocation hook.
- History is advisory. If the projection reader reports invalid or unreadable
  metadata, warn that history is unavailable and recommend reinstalling. Do
  not claim an observation, disclose the raw error or gate the operation.

## Global Constraints

Python >=3.11, existing locked application dependencies, offline tests, local
arm64 and hosted amd64 Python 3.11–3.15. Keep authorization and the facade intact.

## Failure model

- **Actors and deployments** — MCP clients under permissive and restricted
  policies, CLI operators and scripts using the installed application.
- **Invariants and assets at stake** — discovery accuracy, callable operations,
  policy limits, hardware labels and machine-readable stdout.
- **Accepted failure classes** — clients that require a listed gateway need
  named calls to use it, a consequence of exact core membership. Missing
  projection rows retain the existing sparse default.
- **Covered elsewhere** — history schema and validation in #2262, release
  evidence in #2264, core decisions in #2259 and #2260.

## Client guidance and evaluation

On initialization and listing, agents receive workflow guidance and schemas from
the installed catalog under the active policy. Named tools may be unavailable.
Use the existing ceiling correction when instructions name withheld tools.
Discovery performs no model or HMC calls. Offline assertions gate these cases.

| Case | Risk (1–5) | Fixture and pass condition |
| --- | --- | --- |
| Core | 4 | Default policy lists exactly the tools for the ADR IDs, without legacy extras. |
| Partial | 4 | A non-core-only grant gives an empty list and the permitted name still works. |
| Gateway | 4 | Search finds the name and schema. Invoke returns that name and a result equal to the direct response. |
| Refusal | 5 | Withhold the requested power operation. No write occurs and search omits it. |
| Drift | 4 | A missing or additional ID fails exact ADR parity. |
| Cost | 3 | Under the legacy policy, listing needs zero calls and is smaller than the full listing. |

## Trust boundaries

No added or widened permissions or execution paths. Clients supply calls to the
existing registry and gateway, which apply policy and argument validation.
The CLI reads trusted packaged metadata through its validating reader.
Host compromise and authorization redesign are outside this change.
