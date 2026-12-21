# HMC resource UUIDs

## Problem

Resolution imports the client helper that needs the same UUID rules.
Putting those rules in resolution would close an import cycle (#2361).

## Scope

Under [ADR 0469](../../adr/0469-resource-uuid-ownership.md), move the regex and
string predicate into `hmcpctl._resource_uuid`. Re-export that predicate as
`resource_identity.is_uuid` for existing callers, removing its local definition.
Keep name resolution and guard policy there. Document the boundary in AGENTS.md.

Provide strict Pydantic `ResourceUUID` with an anchored pattern and 36-character
limit from the same grammar. Require a whole-string match in Python.
`resource_uuid_key` accepts an object and yields lowercase text only after
validation. Keep original spelling for wire use. Include the leaf in the
VIOS AME and boot source lists for individual hashing.

### Failure model

- Actors and deployments include CLI and MCP callers, HMC feeds and offline tests.
- Invariants include distinct identities, exact names and scoped containment.
- Accepted failures include none within the shared grammar.
- Covered elsewhere are the static guard (#2362) and consumer migrations (#2363–2367).

### Threat model

- Existing inputs are caller selectors and HMC metadata. No entry point is added or widened.
- Treat both sources as untrusted data. Trust the calling Python implementation.
- Reject malformed text without coercion or trimming. Preserve the predicate's
  TypeError on non-strings so they cannot fall through to name lookup. Reject
  invalid keys with ValueError without echoing input. Keep schema errors with callers.
- Authorization, parent verification and envelope parsing remain caller responsibilities.

## Success

For #2360 and #2361, admit only ASCII hexadecimal 8-4-4-4-12 in either case,
including nil and unrestricted version and variant. Case variants share a key.
Names stay exact. Existing selector rules, including ADR 0094 trimming, stay with callers.
ADR 0226 scope still binds. Preserve public exports. Both VIOS arms reject changed UUID source.

## Validation

Use `tests/resource_uuid_cases.py`. Run focused checks with `uv run --no-sync pytest --no-cov`
on `tests/unit/test_{resource_uuid,blank_system_selector,common_resolvers,public_api,system_identity_quick_all}.py`.

- Mode: focused-test. Predicate, strict schema and emitted constraints agree on
  valid, malformed, whitespace, Unicode, missing and non-string cases. Removing
  strictness admits byte strings. An altered hex group fails the predicate corpus.
- Mode: focused-test. Keys reject invalid inputs and distinguish valid identities.
  Skipping validation or lowercasing fails key tests.
- Mode: focused-test. A cold import of the leaf must leave both resolution modules
  unloaded. A back import fails. A local predicate breaks shared identity.
- Mode: focused-test. Changing wire casing, folding a name, mishandling blanks or
  bypassing supplied scope fails selector tests. Added exports fail the API check.
- Mode: focused-test. `tests/test_live_vios_boot_source_arm.py -k "attestation or source_mutation"`
  catches a missing UUID path or acceptance of changed bytes in either arm.
- Mode: task-test-not-applicable. No parser consumes AGENTS.md guidance.
