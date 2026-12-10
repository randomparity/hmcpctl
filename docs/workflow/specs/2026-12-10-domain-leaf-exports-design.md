# Consumer domain leaf exports

[Issue #2217](https://github.com/randomparity/hmcpctl/issues/2217) governs the
pre-release leaf surface. [ADR 0450](../../adr/0450-consumer-domain-leaf-exports.md)
records the selection rule. The [scope inventory](https://github.com/randomparity/hmcpctl/issues/2217#issuecomment-7598730019)
links each operations leaf to a direct production consumer.

## Owning modules and names

Read explicit and relative imports in production CLI and MCP adapters, including
qualified calls through imported module aliases. The [Python library guide](../../python-api.md)
and [kdive contract](../../kdive-tier-a-contract.md) identify third-party import
paths. Select actions that perform the end-user request and input, result and
exception types exposed by those actions. A qualified name used solely to
assemble an execution record, authorize a request, validate an adapter argument
or run a test does not independently qualify. For example, the storage resource
leaf owns the volume-group creation operation, while its low-level command
formatter remains available through explicit imports.

An inventoried leaf declares a literal list of its own names. Follow local type
aliases and field annotations for the selected input and result models. A type
defined elsewhere stays with its owner. The five issue-named leaves expose the
error classes, configuration constructors and profile/document operations, job
polling vocabulary already collected by the jobs initializer, and snapshot
document types, codecs and actions. Existing explicit imports retain all their
bindings, including attributes omitted from the list. No caller migration is needed.

The inventory below names each leaf and an example of its public domain vocabulary.
The implementation keeps the full manifest adjacent to its owning definitions.

| Module under `hmcpctl` | Example |
| --- | --- |
| `config` | `HMCConfig` |
| `errors` | `HMCError` |
| `jobs.core` | `JobOutcome` |
| `operations.affinity.rest` | `PolicyState` |
| `operations.affinity.ssh` | `get_lpar_memopt_score` |
| `operations.inventory.capacity` | `fetch_capacity_report` |
| `operations.inventory.composite` | `fetch_lpar_summary` |
| `operations.inventory.logical` | `read_inventory` |
| `operations.inventory.utilization` | `survey_fleet` |
| `operations.jobs` | `get_job` |
| `operations.logical.holds` | `HoldRefused` |
| `operations.logical.models` | `OperationRecord` |
| `operations.logical.store` | `OperationRefused` |
| `operations.lpar.accelerator` | `set_lpar_accelerator_qos` |
| `operations.lpar.activation` | `power_on_lpar` |
| `operations.lpar.assignments` | `LparPcieAssignments` |
| `operations.lpar.boot_order` | `read_lpar_boot_order` |
| `operations.lpar.configuration` | `configure_lpar_msp` |
| `operations.lpar.console` | `capture_lpar_console_by_selector` |
| `operations.lpar.core` | `delete_lpar` |
| `operations.lpar.creation.core` | `LparCreation` |
| `operations.lpar.creation.workflow` | `create_lpar` |
| `operations.lpar.decommission.core` | `DecommissionResult` |
| `operations.lpar.dlpar` | `modify_lpar` |
| `operations.lpar.handoff` | `prepare_handoff` |
| `operations.lpar.inspect` | `inspect_lpar` |
| `operations.lpar.inventory` | `list_lpars` |
| `operations.lpar.memory.creation` | `CreationMemoryVerification` |
| `operations.lpar.memory.current` | `change_lpar_memory` |
| `operations.lpar.memory.move` | `move_lpar_memory` |
| `operations.lpar.memory.paging` | `switch_lpar_paging_vios` |
| `operations.lpar.memory.persistent` | `list_persistent_memory_volumes` |
| `operations.lpar.memory.statistics` | `reset_lpar_memory_statistics` |
| `operations.lpar.migration` | `migrate_lpar_with_affinity_preflight` |
| `operations.lpar.ownership` | `list_lpar_ownership` |
| `operations.lpar.plan` | `plan_lpar` |
| `operations.lpar.power` | `PowerAction` |
| `operations.lpar.processors.current` | `change_lpar_processors` |
| `operations.lpar.processors.move` | `move_lpar_processors` |
| `operations.lpar.profiles.artifacts` | `restore_system_lpar_profiles` |
| `operations.lpar.profiles.core` | `list_partition_profiles` |
| `operations.lpar.profiles.sync` | `synchronize_lpar_profile` |
| `operations.lpar.provisioning.core` | `attach_disk_to_lpar` |
| `operations.lpar.provisioning.media` | `LparInstall` |
| `operations.lpar.reconfiguration.core` | `ReconfigurePatch` |
| `operations.lpar.reconfiguration.media` | `InstallerMedia` |
| `operations.lpar.security_policy` | `read_lpar_security_policy` |
| `operations.lpar.vtpm` | `read_lpar_vtpm` |
| `operations.metrics.pcm` | `get_pcm_preferences` |
| `operations.partition_state` | `PartitionState` |
| `operations.storage.cluster` | `create_logical_unit` |
| `operations.storage.iso_upload` | `upload_iso` |
| `operations.storage.optical` | `create_media_repository` |
| `operations.storage.physical_volumes` | `list_physical_volumes` |
| `operations.storage.resources` | `list_volume_groups` |
| `operations.storage.volume_groups` | `extend_volume_group` |
| `operations.systems.core` | `list_systems` |
| `operations.systems.fleet` | `FleetListing` |
| `operations.systems.health` | `fetch_fleet_health` |
| `operations.systems.processor_pool_update` | `update_shared_processor_pool` |
| `operations.systems.processor_pools` | `list_shared_processor_pools` |
| `operations.systems.profiles` | `list_system_profiles` |
| `operations.templates.core` | `list_partition_templates` |
| `operations.updates.models` | `ConsoleUpdateSource` |
| `operations.updates.service` | `update_console_software` |
| `operations.users.core` | `create_user` |
| `operations.vios.boot_order` | `read_vios_boot_order` |
| `operations.vios.core` | `list_vios` |
| `operations.vios.install` | `install_vios` |
| `operations.vios.labels` | `list_vios_fc_port_labels` |
| `operations.virtualization.adapters` | `list_adapters` |
| `operations.virtualization.network` | `list_virtual_switches` |
| `operations.virtualization.pcie` | `assign_dedicated_pcie_slot` |
| `operations.virtualization.vnic` | `list_fc_ports` |
| `operations.virtualization.vnic_policy` | `VnicPolicy` |
| `snapshots.models` | `LparSnapshot` |
| `snapshots.operations` | `capture_lpar_snapshot` |

## Failure model

- A manifest can disappear, omit a documented action, include a helper or name
  a missing binding. Exercise Python star imports on all inventoried modules.
  Use independent expected names from the audited callers, documentation and
  model fields for each leaf. Compare every imported name and object with those
  expectations. Removing a sibling action such as `reduce_volume_group` must
  fail even when the leaf still exports its example `extend_volume_group`.
- An incidental import can remain accessible intentionally. Explicitly import
  a previously accessible dependency and verify star import excludes it.
- The existing facade and initializer tests detect additions to either boundary.
  The change adds literals to domain modules and does not execute HMC calls.
  No wire, transport, persisted-state or release compatibility change is involved.
