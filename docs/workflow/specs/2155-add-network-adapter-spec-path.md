# Add-network-adapter path takes ClientNetworkAdapterSpec

Issue #2155 (epic #2139, parent #2142). The 11 virtual Ethernet creation parameters were
repacked at each of three layers (document builder, client mixin, operation) and again by
every caller. #2154 added `ClientNetworkAdapterSpec` (`documents/adapters.py`), whose
`__post_init__` already runs the creation validation. The add path now takes that value.

## Contract

- `build_client_network_adapter_document(spec)`, still `@escapes_string_arguments`. It no
  longer validates: the spec validated itself at construction. Every string field of the spec
  is a closed vocabulary (MAC hex, `all`/`none`), so the escaper has no free-form string to
  escape in this builder.
- `AdaptersMixin.add_network_adapter(lpar_uuid, spec)`.
- `operations.add_network_adapter(hmc, lpar_name_or_uuid, spec, *, system_name_or_uuid=None,
  ownership_override=False)`. It still runs `require_vlan_id("port_vlan_id", ...)` first,
  then authorizes, then submits `spec` unchanged. The verification dict (`checked_fields`
  basis) is derived from the spec by one helper that copies list values; it is never
  splatted into a call.
- Callers build the spec: `server_tools/virtualization/adapters.py` and
  `cli_commands/virtualization/adapters.py` from their flat parameters (wire schema and
  flags unchanged); `reconfiguration/network.py` and `provisioning/core.py` from VLAN and MAC.
  Provisioning and reconfiguration build `ClientNetworkAdapterSpec(port_vlan_id=..., mac_address=...)`;
  in reconfiguration the spec is built inside the existing `try`, so a `ValueError` still
  becomes `EffectNotApplied`. The operation snapshots the spec's list fields once before its
  first await (`dataclasses.replace`), so the tool and CLI need no copy of their own.
- `HMCClient` domain methods are not stable API (ADR 0118); no shim, no re-export.
  `tests/unit/test_public_api.py` is untouched.

## Invariants

- XML is byte-identical: the builder body is unchanged apart from reading the spec.
- Validation wording is unchanged for every message the tests pin. Field validation now
  happens where the spec is constructed, before the operation's PVID check: a direct operation
  caller with both an invalid PVID and an invalid field sees the field error first. A MAC
  rejection quotes the raw value rather than its escaped form, and an invalid `--mac` becomes
  a `BadParameter` before the CLI confirm prompt.
- List fields stay `list`; the escaper's tuple rule is untouched.
- MAC format is now checked at spec construction rather than inside the builder, so a bad
  MAC fails before authorization and before any HMC call.

## Failure model

- Actors and deployments: local operator via CLI; MCP clients via the stdio server;
  internal workflow callers (provision, reconfigure). No other deployment.
- Invariants at stake: generated ClientNetworkAdapter XML sent to the HMC; validation
  messages that tests and clients pin; the `hmc_add_network_adapter` schema and CLI flags.
- Accepted: a caller bypassing spec validation via `object.__setattr__` is not re-checked
  (frozen dataclass, in-process callers only). The ordering and quoting differences above
  (invalid input, still an error).
- Covered elsewhere: update path (#2154); provisioning dedupe (#2148); escaper rules (ADR 0042).

## Validation

- Contract: builder takes spec. Mode: focused-test. `tests/unit/test_documents.py` and
  `test_documents_v10r3.py` call `build_client_network_adapter_document(Spec(...))`; red
  is the TypeError on the old signature; green is `uv run --no-sync pytest tests/unit/test_documents.py
  tests/unit/test_documents_v10r3.py` with unedited expected XML and messages.
- Contract: mixin and operation take spec. Mode: focused-test. `tests/unit/test_client_adapters.py`,
  `tests/unit/test_network_adapter_creation.py`, `tests/vios/test_adapters.py`; red is the
  signature mismatch; green runs those files.
- Contract: callers migrated, schema and flags unchanged. Mode: focused-test.
  `tests/app/test_cli_network_adapter_creation.py`, `tests/unit/test_lpar_reconfigure_networks.py`,
  `tests/lpar/test_provision_tool.py`, `tests/lpar/test_selector_signatures.py`; green runs them.
- Contract: escaping harness. Mode: focused-test. `tests/unit/test_xml_escaping.py` samples the
  builder's dataclass parameter; red is its TypeError on the spec; the harness is adjusted so
  the closed-vocabulary spec stays covered. Green runs that file.
- Contract: no `**selected` splat or `fields = {` repack remains in the add path. Mode: focused-test.
  A structural AST test in `tests/unit/test_network_adapter_creation.py`; red before migration.
