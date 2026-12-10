# Share tool security metadata across CLI and MCP

## Problem

[#2216](https://github.com/randomparity/hmcpctl/issues/2216) identifies three CLI metadata
readers that reach `server_tools.catalog`. Its imports load the concrete MCP registry modules.
The producer and its two consumers need the same classifications even when only the CLI runs.

## Scope and success

[ADR 0449](../../adr/0449-adapter-independent-tool-catalog.md) moves existing security
classifications into `hmcpctl.tool_catalog`. The metadata type stays in
`hmcpctl.tool_security` under [ADR 0444](../../adr/0444-core-tool-security-metadata.md).

| Reader | Required behavior (source for each row is #2216 Expected) |
| --- | --- |
| CLI root and mirrored tool commands | Parse the same hold options and use the same read and system-write markers and fail-closed call context. |
| CLI capabilities | Preserve the operation, tool-name, and maturity projection. |
| CLI config init and diff access policy | Preserve policy text and policy compilation against the full catalog, and reject invalid catalog records and policy compilation failures. |
| MCP composition, discovery and dispatcher | Preserve registration membership, primary exposure, schema annotations, effective-permissions results and the records used for authorization and holds. |

The first three read the neutral catalog without importing `server_tools` or
`tool_registry`. The MCP composition path still loads its adapters. Metadata for ordinary
handlers moves out of decorator arguments. The decorator binds by registered name and
validates the record against the real callable. Known identity parameters must have
matching selectors. Explicit extra selectors are checked against the signature or declared
fields. The identity-name table also checks the kind of recognized nested fields. Custom
extra kinds come from the catalog. Field-for-field parity preserves shipped extras the argument table cannot infer.
Specialized registration sites read their records from the same catalog. The callable
check still runs under the existing ceiling for factory-built handlers. The optional
command retains its unconditional import-time signature check. Record validity and
name-claim checks run independently of the ceiling. Keep the registered and primary MCP names and the arbitrary
command opt-in. Direct old-catalog metadata consumers use the neutral owner, including
the capability evidence reader. The MCP catalog retains the module tuple and primary set.

### Global constraints

Python >=3.11. Existing app extra and locked dependencies carry forward. Local macOS arm64
and hosted Linux amd64 Python 3.11–3.15 verification retain their existing roles. Use
`just setup` and `uv run --no-sync`. The work stays synthetic and does not contact an HMC.
Security type extraction belongs to #2186. Permission policy changes belong to #2180.

## Failure model

- Actors and deployments — CLI operators, MCP client principals, and maintainers editing
  packaged tools. Served applications can grant subsets of the catalog and optionally
  permit the arbitrary command. Local CLI discovery and policy generation run without MCP.
- Invariants and assets — preserve the shipped classifications, policy and hold decisions,
  registered tools, and exposed metadata at each listed reader.
- Accepted failure classes — none introduced by the change.
- Covered elsewhere — unavailable HMCs and malformed deployment policies retain existing
  client and access-policy handling. Permission policy ownership stays with #2180.

| Failure | Required response and evidence |
| --- | --- |
| A CLI path imports a concrete MCP adapter again | An isolated process imports the CLI and runs capabilities, config init and diff, and mirrored help with server and registry imports blocked. |
| A record is omitted, a name or operation is repeated, or the callable shape drifts | The index refuses malformed and duplicate records, including invalid connection and selector identifiers. MCP refuses duplicate names during collection and across registration sites before filtering. Binding refuses unknown or contradictory records, and composed registration tests compare all names against the real map. Exercise these refusal paths with synthetic handlers. |
| An authorization classification or catalog entry changes during the move | Compare all base-head records field for field, and exercise registration, primary discovery, annotation, target and connection policy, effective permissions, and hold behavior with existing synthetic contracts. |

### Threat model

- Added or widened trust boundaries — none. Compiled policy and the packaged catalog supply
  the registration ceiling and dispatch wrapper. A CLI operator supplies the policy output
  path and mirrored command arguments. An MCP principal supplies target identities, connection
  selectors and hold tokens.
- Trust placement — records and handler code ship together as package artifacts. Caller
  arguments do not select a classification or change its effect or target completeness.
- Controls — the catalog validates record fields independently of CLI and MCP. The adapter
  checks path, kind and requiredness against bindable callables, then preserves the catalog's
  selector order for denial messages. Existing ceiling, dispatch authorization, hold guards and
  policy generation validation apply the same records and retain their current denial behavior.
- Out of scope — package tampering and the policy-authoring decisions tracked in #2180.

## Validation

Run the new CLI probe on the base to observe the prohibited import, then on the candidate
to observe successful JSON, policy generation and comparison, and mirrored help. Use a
focused mutation of the catalog binding to show the refusal test detects selector drift,
then restore it. Compare the base catalog to the candidate using an external, temporary
serialization of all record fields. Use the existing actual CLI and MCP contract tests
and `just verify`, including the MCP handshake, CLI group load and artifact checks. Run
`uv run --no-sync prek run --all-files` and require hosted CI on the candidate.
