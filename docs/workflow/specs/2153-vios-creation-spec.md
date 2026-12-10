# create_vios takes ViosCreation

Issue #2153 (epic #2139, after #2151 and #2152). `create_vios` took 14 loose parameters, built a
`PartitionCreationSpec` from them, and used the spec #2151 introduced for the `mksyscfg` path.

## Contract

- `ViosCreation` (`operations/vios/core.py`) is `@dataclass(frozen=True, slots=True)`. Required
  fields: `name`, `resources`. Optional fields keep the old parameter names, types and `None`
  (or empty tuple) defaults: `vtpm_settings`, `security_policy`, `hardware_mem_encryption`,
  `hardware_mem_expansion`, `memory_layout`, `max_virtual_slots`, `virtual_serial_adapters`,
  `creation_memory`, `affinity_group_id`, `start_settings`.
  LPAR-only fields (`partition_id`, `settings`, `reporting_settings`, `physical_io`,
  `creation_sriov`, `virtual_scsi_adapters`, `keylock`, stamping) are not fields.
- `create_vios(hmc, system_name_or_uuid, creation: ViosCreation)`. `ViosCreation.to_native_spec()`
  returns the `PartitionCreationSpec(..., "Virtual IO Server", ...)` the body built inline.
- Callers migrated: `server_tools/vios/core.py` (`hmc_create_vios`), `cli_commands/vios/core.py`
  (`vios create`), `scripts/live_test/arms/lpar_boot_start.py`, and every test call.
- MCP tool parameters and CLI flags stay flat; no compatibility re-export; `ViosCreation` is not
  added to `hmcpctl.api`.
- `HMCClient.create_vios(system_uuid, vios_xml)` (`client/client_systems.py`) is the REST
  transport for a prebuilt document. It shares only a name with the operation, takes none of these
  fields, and is unchanged.

## Invariants

- Validation order and wording are unchanged. The `TypeError` guards for start settings, creation
  memory, memory layout, security policy and vTPM stay in `create_vios` (a frozen dataclass does
  not check field types); each is still evaluated in the old order before any HMC access.
- The `mksyscfg` record and the REST VIOS document are byte-identical for every existing test
  input; the existing creation tests keep their expected records and change only the call form.
- `to_native_spec()` applies the same `or`-defaulting of `None` features as the old inline code.

## Failure model

A caller using the old positional or keyword form fails with `TypeError` at the call, never with a
changed record. A `None`-versus-default divergence would change a record and is covered by the
existing record-equality tests for vTPM, security, memory, layout, serial, start, affinity and
hardware-memory VIOS creation. A wrong-typed field still raises the same `TypeError` message
because the guards run against `creation.<field>` in the old order.

## Excluded

`create_lpar_via_cli` (#2152, done); `operations/vios/install.py` (#2147, done); `PollSchedule`
adoption in `operations/vios/` (#2160); nested MCP/CLI schemas.
