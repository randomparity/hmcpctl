# SSH imports and REST client ownership

## Outcome

Importing SSH console support and SSH selectors in fresh interpreters leaves
`hmcpctl.client.core` unloaded. Console byte parsing and selectors using a supplied
client also operate without loading that implementation. See
[ADR 0448](../../adr/0448-defer-rest-client-construction-in-ssh.md).

## Design

Keep the two existing config-based constructor calls in the branches that manage their
sessions. Load the constructor at each call. The console's client appears only in
postponed annotations. Use the same annotation-only import for the selector signatures.
Tests that replace the constructor use its defining module. The console, selector API,
transport fallbacks and installed partition guard keep their existing responsibilities.

## Global constraints

Python >=3.11. Preserve the existing partition hold policy and runtime authorization.

## Failure model

- Actors and deployments include core-library consumers, CLI callers and MCP callers.
- Preserve borrowed-client ownership, config-based cleanup, lookup order and the transport
  fallback destination. When the hold guard requires a mutation to prove ownership, a held
  partition without a matching hold ID and an unidentifiable partition both cause refusal.
- A genuine transport failure can reach the existing SSH fallback on ordinary UUID lookups.
- Changes to authorization and hold policy belong to #2180. Boot and catalog belong to
  the other #2188 slices.

## Threat model

Callers supply partition selectors to the existing identity and hold hooks. Configuration
and injected clients supply the lookup destination. Preserve these existing trust boundaries.
UUID checks precede reads. When the installed guard requires name resolution, the
identity resolver checks the resolved partition and lookup failure reaches the unresolved-name
refusal. Read calls and mutations with a matching hold ID keep their ADR 0193 handling.
This change introduces no new destination, credential handling, or authority to change holds.

## Verification

Check console and selector imports in separate isolated Python processes. Exercise console
text and a borrowed client's UUID lookup before checking the module cache again. Exercise
config-owned REST success, transport fallback, and context entry and exit in selector tests.
Use the installed hold policy and a real temporary hold with synthetic REST responses to
check refusal when a name identifies the held partition and when its identity cannot be verified.
