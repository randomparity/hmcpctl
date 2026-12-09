# create_lpar_via_cli takes PartitionCreationSpec

Issue #2152 (epic #2139, after #2151). `create_lpar_via_cli` took 22 loose parameters
and `_create_via_cli` rebuilt them from `LparCreation` plus a `**native_options` splat.

## Contract

- `create_lpar_via_cli(config, system_name, spec: PartitionCreationSpec) -> str`
  (`ssh/lpar.py`). No other parameters; no `**native_options` anywhere in the creation path.
- `_create_via_cli` builds `creation.to_native_spec()`, then `replace`s `profile_name=None`
  in controller mode and `start_settings` with the resolved `start_admission.settings`
  after `recheck_start_controllers` runs (ordering retained, now pinned by
  `test_resolved_start_settings_replace_the_spec_after_the_recheck`).
- `create_vios` is not migrated (owner #2153). Its call site takes `features.inputs.spec`,
  the spec #2151 already built, with the same two `replace` steps.
- The three live arms build a `PartitionCreationSpec` directly. Where they passed
  `physical_io=None` they now pass `LparPhysicalIO()`, which renders the same record.
- MCP tools and CLI flags stay flat; no compatibility re-export.

## Invariants

- The `mksyscfg` line is byte-identical: every existing creation test, unchanged in its
  expected record, passes against the new signature. Default feature dataclasses
  (`LparSettings()`, `LparStartSettings()`, ...) emit no pairs and pass their validators,
  so replacing "omitted" with "default" changes nothing.
- Validation order and wording are unchanged. The `TypeError` guards for start settings,
  creation memory, memory layout, vTPM and security policy stay, because a frozen dataclass
  does not check field types.
- `profile_name=None` still omits `profile_name` from the record.

## Failure model

A caller handing the old keyword arguments fails with `TypeError` at the call, not with a
changed record. A default-versus-`None` divergence would change a record and is covered by
the existing record-equality tests across settings, reporting, vTPM, security, I/O, serial,
memory, layout, start, affinity and hardware-memory creation.

## Excluded

`create_vios` migration (#2153); nested MCP/CLI schemas; repointing importers of
`DEFAULT_PROFILE_NAME` from `ssh.lpar` (unaffected: the name is still imported there).
