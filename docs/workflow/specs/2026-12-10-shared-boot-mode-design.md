# Shared boot modes for creation and PowerOn

The creation document imports the higher-level jobs package to obtain a
type and a derived set. [ADR 0447](../../adr/0447-shared-boot-mode-vocabulary.md)
places both in a leaf module under `hmcpctl.documents`.

## Contract

The literal lists `norm`, `dd`, `ds`, `of` and `sms` in that order.
Creation accepts omission and emits a supplied mode as the native
`boot_mode` value. Ordinary PowerOn defaults to `norm` and serializes the
selected mode as the `bootmode` job parameter. Network boot requires `norm`
and omits `bootmode` from its job parameters. Existing invalid-input, OS400
creation and netboot checks continue to run in their present owners. The CLI and MCP
PowerOn inputs retain the five choices and their default.

Job requests import the boot module and qualify its two names. The jobs package
drops its two aggregation imports. The creation, CLI and MCP modules import from
the lower owner. No migration touches persisted state.

## Global constraints

Python >=3.11. Use existing dependencies. Hosted CI targets amd64.
The stable facade retains the exact six exports specified by ADR 0118.

## Failure model

- Actors and deployments include Python library consumers, CLI operators and MCP clients.
- Invariants include isolated creation imports, equivalent validation and payloads, and schema order.
- Accepted failure class: old domain imports fail, as authorized in #2214.
- Covered elsewhere: SSH isolation (#2215), CLI catalog ownership (#2216) and the stable facade test.

## Verification

Import the creation document in a fresh interpreter, check the jobs module cache
and verify removal of both old jobs names. Pin the canonical literal and set to the
five known values. Exercise creation settings, PowerOn XML, CLI flags and the MCP
input schema. Compare the generated tool reference and run the repository guardrails.
