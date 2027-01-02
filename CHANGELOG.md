# Changelog

Changes follow [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Collect
user-facing changes under Unreleased, including changes to the supported Python API.
The first release has no itemized changes. From 0.3.0 onward the
operator tests the exact candidate commit and publishes results with the
[GitHub release](https://github.com/randomparity/hmcpctl/releases).
See [release preparation](docs/development.md#docs-and-changelog).

## [Unreleased]

The Unreleased comparison and 0.3.0 release links depend on publication of v0.3.0.
Until then, see
[changes since v0.2.0](https://github.com/randomparity/hmcpctl/compare/v0.2.0...HEAD).

### Removed

- Retired the live-test runner, recovery commands and release-window tooling.
  [Read-only capture](docs/live-testing.md) remains available for offline fixtures.
  Hardware qualification for 0.3.0 remains outstanding.

### Fixed

- `resume` no longer creates a partition a second time on its own (#2578, ADR 0559). When a
  create's outcome is unknown and no partition is listed, `hmc_provision_lpar` and
  `hmcpctl lpars provision` stop until the caller confirms, for that call only, with
  `confirm_partition_absent=true` or `--confirm-partition-absent`.
- `list_systems` and `get_system` in `hmcpctl.api` raise `HMCError` when an operating system
  returns an empty detail reply (#2690). They previously returned only its summary.
  `fetch_capacity_report` raises the same error in that case instead of `ValueError`.

## [0.3.0] - 2026-12-14

**Candidate prepared on this date.** The publication date and hardware results belong
to the GitHub release. This entry describes intended coverage.

The [45 core operations](docs/adr/0454-consumer-driven-release-verification.md#decision)
cover a simple LPAR lifecycle from inventory and ownership through resizing, installation,
power, console access and deletion. The
[compatibility guide](docs/compatibility.md#the-030-core-contract)
explains how the contract applies to Python, MCP and CLI users. Qualification requires
the full set of scenarios, including a fresh saved profile and directed network boot,
on the exact commit the operator tags.

### Known issues

- MCP clients restricted to listed tools cannot call the search or invocation gateways.
  Inventory via `hmc_inventory`, planning, reconfiguration and operation status
  are also absent from the default list.
- A successful power job alone says nothing about installer progress. On HMC V10R3,
  an activated partition in SMS can refuse a dynamic resource change. That refusal
  blocks qualification of the affected scenario.
- Creating storage in a volume group can overwrite concurrent changes. Coordinate
  writers through provisioning and cleanup. Interrupted writes can leave resources
  allocated. Reconcile them before retrying.

The 177 operations below are outside the core. They remain available subject to their
guards, with no release promise. The lists group operation IDs by the
[hardware history](docs/capabilities/hardware-history.md) packaged at preparation.
For each ID in the first group, an earlier commit has a successful observation.
The second group has none recorded. Use `hmcpctl capabilities --json` for dates and provenance.

#### hardware-verified (79)

- `adapter.add_vfc`, `adapter.add_vscsi`, `adapter.delete`, `adapter.get`, `adapter.list`
- `boot_order.clear`
- `cluster.get_pool`
- `console.info`, `console.list_resources`
- `health.fleet`
- `inventory.logical`
- `io_slot.list`
- `lpar.get_memopt_score`, `lpar.get_minimum_affinity_policy`, `lpar.get_msp`,
  `lpar.get_proc_compat`, `lpar.list_memopt_scores`, `lpar.modify`, `lpar.plan_memopt_scores`,
  `lpar.plan`, `lpar.reconfigure`, `lpar.rename`, `lpar.set_proc_compat`, `lpar.summary`
- `lpar_profile.backup`, `lpar_profile.sync`
- `media.create`, `media.get_repository`, `media.resize_repository`
- `memory_pool.list`
- `metrics.aggregated_links`, `metrics.aggregated`, `metrics.processed_links`, `metrics.processed`
- `network.create_network`, `network.delete_network`, `network.list_bridges`,
  `network.list_networks`, `network.list_sea`
- `pcie.assign_dedicated_slot`, `pcie.list_dedicated_slots`, `pcie.list_sriov_physical_ports`,
  `pcie.unassign_dedicated_slot`
- `pcm.get_preferences`, `pcm.set_preferences`
- `placement.find`
- `pmem.create_volume`, `pmem.delete_volume`, `pmem.get_volume`, `pmem.list_volumes`,
  `pmem.rename_volume`
- `processor_pool.get`, `processor_pool.list`
- `remote_access.get`
- `resource_group.list_memopt_scores`, `resource_group.plan_memopt_scores`
- `resource_role.list`
- `snapshot.capture`
- `storage.attach_disk`, `storage.extend_disk`, `storage.list_mappings`
- `system.get_memopt_score`, `system.get_proc_compat_modes`, `system.plan_memopt_score`,
  `system.summary`
- `task_role.list`
- `template.get`, `template.list`
- `tools.invoke`
- `user.create`, `user.delete`, `user.get`, `user.list`
- `vios.backup`, `vios.list_backups`, `vios.restore`
- `vios_label.create_vfc_group`, `vios_label.remove_vfc_group`, `vios_label.update_vfc_group`

#### never-on-hardware (98)

- `adapter.update_network`
- `cluster.create_logical_unit`, `cluster.delete_logical_unit`, `cluster.list_pools`,
  `cluster.list`
- `command.run`
- `config.list_hosts`
- `lpar.configure_reporting`, `lpar.configure_security_policy`, `lpar.configure_vtpm`,
  `lpar.configure`, `lpar.dump_restart`, `lpar.get_reporting_settings`,
  `lpar.get_security_policy`, `lpar.get_settings`, `lpar.get_vtpm_settings`, `lpar.migrate_abort`,
  `lpar.migrate_affinity`, `lpar.migrate_recover`, `lpar.migrate_validate`, `lpar.migrate`,
  `lpar.move_memory`, `lpar.move_processors`, `lpar.remote_restart`,
  `lpar.reset_memory_statistics`, `lpar.set_accelerator_qos`, `lpar.set_minimum_affinity_policy`,
  `lpar.set_msp`, `lpar.switch_paging_vios`
- `lpar_profile.delete_backup`, `lpar_profile.delete`, `lpar_profile.list_backups`,
  `lpar_profile.list`, `lpar_profile.read`, `lpar_profile.restore`, `lpar_profile.set_default`,
  `lpar_profile.update`
- `media.create_repository`, `media.delete_repository`, `media.load`, `media.unload`
- `memory_pool.remove`
- `network.list_fc_ports`
- `operation.status`
- `permissions.describe`
- `processor_pool.update`
- `remote_access.configure`
- `snapshot.assess_affinity`, `snapshot.inspect`, `snapshot.validate`
- `sriov.set_mode`
- `storage.create_volume_group`, `storage.delete_volume_group`, `storage.extend_volume_group`,
  `storage.list_physical_volumes`, `storage.reduce_volume_group`
- `system.modify`, `system.power_off`, `system.power_on`
- `system_profile.activate`, `system_profile.create`, `system_profile.delete`,
  `system_profile.list`, `system_profile.update`
- `template.deploy`
- `tools.search`
- `update.console`, `update.firmware`, `update.list_ptfs`, `update.vios`
- `upgrade.vios`
- `user.modify`
- `vios.configure_security_policy`, `vios.configure_vtpm`, `vios.create`, `vios.delete`,
  `vios.get_security_policy`, `vios.get_vtpm_settings`, `vios.get`, `vios.install`,
  `vios.power_off`, `vios.power_on`, `vios.read_boot_order`, `vios.set_boot_order`
- `vios_label.list_fc_ports`, `vios_label.list_vfc_groups`, `vios_label.remove_fc_port`,
  `vios_label.set_fc_port`
- `vios_profile.delete`, `vios_profile.list`, `vios_profile.read`, `vios_profile.save_current`,
  `vios_profile.set_default`, `vios_profile.update`
- `vnic.add`, `vnic.list`, `vnic.remove`, `vnic.update_policy`

### Added

- [`hmcpctl.api`](docs/python-api.md) now exposes 45 operations alongside the six
  connection exports. The 19 reads, 13 lifecycle mutations, eight installation and
  power operations and five workflows use the caller's authenticated client. Their
  public types and exceptions are part of the supported API. Keep job handles for
  explicit waits. For journalled workflows, inspect `next_action` before resuming.
- `hmcpctl lpars provision --install` takes a JSON installer request. Use
  `--boot deferred` to attach a console before continuing with the original request ID
  and `--continuation boot`. Boot and resume require a fresh writer-window assertion.
- `hmc_power_on_lpar` supports directed static IPv4 network boot on an inactive
  AIX/Linux partition. It needs a saved profile with a unique matching MAC address,
  an allowlisted server and an MCP grant that enables `allow_netboot`.
- `hmc_list_shared_processor_pools`, `hmc_get_shared_processor_pool` and
  `hmc_update_shared_processor_pool` expose pool inventory and non-default pool updates
  with readback. The CLI equivalents are `processor-pools list`, `get` and `update`.
  Creation and modification can assign a shared partition to a configured pool.
- `hmc_list_physical_volumes`, with CLI `storage list-pvs`, lists a VIOS's physical volumes
  and classifies each disk as `free`, `volume_group`, `mapped` or `unknown` (#2102, ADR 0402).
  It reads only the guarded VIOS, volume-group and mapping GETs. A disk is `free` only when the
  VIOS is running with RMC active, no group or mapping claims it, the VIOS reports it available,
  and it is neither Fibre Channel nor iSCSI backed. Anything the data cannot prove is
  `unknown` with a reason. It checks only the selected VIOS.
- `hmc_extend_virtual_disk` and `hmc_resize_media_repository`, with CLI `storage extend-disk`
  and `storage resize-media-repo`, grow a virtual disk or the media repository to a target
  size in whole GiB (#1979, ADR 0399). Growth is permanent and shrinking is refused. Each
  refuses rootvg, a target beyond the group's free space, and a target that is not a whole
  number of the group's physical partitions, which it reads with `lsvg` over the HMC CLI.
  The result is verified by readback. A failure after the write is sent is reported as
  possibly applied and is never retried. A mapped disk's client partitions must pass the
  ownership check and must rescan to see the new size.
- `hmc_extend_volume_group`, `hmc_reduce_volume_group` and `hmc_delete_volume_group`, with CLI
  `storage extend-vg`, `storage reduce-vg` and `storage delete-vg`, change VIOS volume groups
  (#2052, ADR 0379). Extend requires eligible free disks. Reduce and delete require an
  empty, unmapped group; reduce retains at least one member and delete requires explicit
  data-loss acknowledgement. Each operation protects rootvg and verifies its result by
  readback. Verification for this change uses captured responses and offline fixtures.
- `hmc_create_lpar` and `hmcpctl lpars create --virtual-scsi-adapters` accept typed vSCSI
  client adapter records for AIX/Linux and IBM i partitions (#1980, ADR 0376). Each record
  names one ownership-authorized VIOS on the same system and is written in the single
  creation record. The result compares the saved profile record by record and states that no
  VIOS server adapter or mapping was created and that pairing is unproven.
- `hmc_get_adapter` (CLI `adapters get`) reads one vSCSI or vFC client adapter of a partition by
  UUID. It refuses an adapter the partition does not own (ADR 0374).
- vSCSI and vFC client adapter results from add, get and list carry `paired_identity`: the
  remote partition ID and slot, the VIOS UUID, and for vFC the WWPN pair.
- Virtual persistent-memory volumes: `hmc_list_persistent_memory_volumes`,
  `hmc_get_persistent_memory_volume`, `hmc_create_persistent_memory_volume`,
  `hmc_rename_persistent_memory_volume` and `hmc_delete_persistent_memory_volume`
  (`hmcpctl lpars pmem-list`, `pmem-show`, `pmem-create`, `pmem-rename` and `pmem-delete`)
  manage DRAM-backed volumes through the HMC REST API. Create, rename and delete name the
  partition the volume is assigned to and are guarded by its ownership token. Create requires
  an inactive AIX/Linux partition with a spare volume slot and a size that is a multiple of the
  system's advertised block size. Delete destroys the volume's data: it needs
  `acknowledge_data_loss` (`--acknowledge-data-loss`) and an inactive partition (ADR 0373).
- IBM i creation accepts a virtual `load_source_slot` and `alt_restart_device_slot` when the
  slot is the local slot of a vSCSI client declared in the same request (#1981, ADR 0382).
  The saved profile is checked for each bound role before the profile is applied. Any other
  virtual slot, and every virtual console slot, is refused before effects.

- CPython 3.15 joins 3.11–3.14 in the CI verification matrix: static gates, all four test
  groups, the combined coverage floor, and the wheel smoke run on it (#608).

### Changed

- ST39 release verification now requires a separate authorized running guest
  to test increases and restoration of memory and shared processor entitlement.
  Recovery independently checks the guest without writing to it (#2311).
- MCP `tools/list` now exposes permitted core tools. The full catalog still includes
  non-core tools. Clients can call permitted tools by name or use `hmc_invoke_tool`
  for eligible targets. Gateway access still requires a grant.
- CLI commands mapped to non-core operations warn on stderr with their hardware
  history. Core commands and unmapped commands omit this warning. JSON stays on stdout.
- `hmcpctl capabilities` and the tool reference separate implementation from
  append-only hardware history. Historical results retain their original commit.
  The published release matrix establishes exact-tag coverage. The old closure
  fingerprints, age checks and promotion process no longer govern releases.
- Redirected inventory TSV escapes control and Unicode format characters. Decode
  field escapes when consuming that output (ADRs 0404 and 0417).
- LPAR creation now lets the HMC apply its trusted system key rule when a request
  combines simplified remote restart with a nonzero keystore (ADR 0377).
- Runtime dependency floors rise to `asyncssh>=2.24.2`, `httpx>=0.29.0`, `pydantic>=2.14.4` and
  `pydantic-settings>=2.16.4`. The `app` extra now pins `typer==0.29.3`, up from 0.27.3, and
  `uvicorn==0.55.0`, up from 0.54.0 (#2196).

- Native IBM i (OS400) creation without `physical_io.console_slot` is refused before any write,
  instead of failing at the HMC (#1981). No console default is inserted. When a request's
  other inputs (for example serial or vSCSI records) select controller-mode creation on a
  PowerVM management controller, an IBM i request is therefore refused too, because the
  console is initial-profile I/O that controller mode refuses.

- `hmcpctl lpars create` and `hmcpctl vios create` no longer echo an unknown key name from
  `--virtual-serial-adapters` inline JSON in their usage error; the error names the validation
  type at that position instead (#1980).
- `hmc_add_vscsi_adapter` and `hmc_add_vfc_adapter` refuse, before sending anything, a
  `vios_partition_id` that is not exactly one VIOS on the client partition's managed system.
- The `app` extra now pins `fastmcp-slim[server]==4.2.6`, up from 4.1.4; `mcp` and `mcp-types`
  stay at 2.3.0.

### Fixed

- The Python API compares UUIDs case-insensitively in partition-scoped
  Ethernet and virtual SCSI adapter `SELF` links (#2306).
- When saving a new LPAR profile, hmcpctl can recognize success with only
  `returnCode=0` in the job results. The job must match the request, and
  readback must identify the new profile by name and UUID (#1867).
- On inactive partitions, the Python API can add the first Ethernet adapter
  or verify a saved profile when the HMC returns HTTP 204 for an empty adapter
  collection. It requires independent confirmation from the HMC CLI over SSH
  for each empty Ethernet or virtual SCSI inventory (#2309).
- On macOS, the release runner briefly waits for an exiting child after a
  permission error while stopping its process group. It still reports the
  error unless it can confirm the group is gone (#2279).
- Provisioning can widen the reference-code search when newer codes crowd out the
  pre-boot baseline. An incomplete history without boot evidence requires operator
  attention (ADR 0388).
- Installer-media detach checks authorization against the provisioned VIOS. A
  continuation must refer to the original operation (ADR 0392).
- `hmc_add_vfc_adapter` sends `kb="CUR"` on its connecting fields. V10R3 refused the old
  `kb="CUD"` document with REST0001, so the add never succeeded.
- `hmcpctl` and `python -m hmcpctl` no longer print `CryptographyDeprecationWarning:
  DSA is deprecated` warnings on stderr when `cryptography` 51 is installed (#2252, ADR 0453).
  asyncssh raises them at import. The CLI entry point ignores only that message from
  `asyncssh.crypto`; importing `hmcpctl` as a library leaves warning filters unchanged.

## [0.2.0] - 2026-11-13

0.2.0 ships the logical LPAR workflow through the policy-filtered primary MCP catalog
(ADR 0189, ADR 0330). An MCP agent can do all of the following with the primary tools, and
reach the specialist catalog through `hmc_search_tools` and `hmc_invoke_tool`:

- plan a partition and provision it with owned root storage;
- list it in the logical inventory, reconfigure it and inspect it;
- hand it to an external consumer such as kdive's adopt-only BYOH provider under a hold;
- power it, and decommission it with explicit owned-resource cleanup.

The consumer contract is epic #1215. The stable Python API is still the six-name
`hmcpctl.api` facade of ADR 0118.

### Verified

These nine operations passed a live run (ST73, the `logical-workflow` arm) on HMC V10R3 M1060
managing a POWER9 system. The verification ledger reads `current` for each at the release
commit:

- `lpar.plan` (`hmc_plan_lpar`)
- `provision.lpar` (`hmc_provision_lpar`)
- `inventory.logical` (`hmc_inventory`)
- `lpar.reconfigure` (`hmc_reconfigure_lpar`)
- `lpar.inspect` (`hmc_inspect_lpar`)
- `lpar.prepare_host_handoff` (`hmc_prepare_host_handoff`)
- `tools.invoke` (`hmc_invoke_tool`)
- `lpar.power` (`hmc_power_lpar`)
- `lpar.decommission` (`hmc_decommission_lpar`)

The claim covers the MCP tools the run called and what it asserted
([`docs/live-testing.md`](https://github.com/randomparity/hmcpctl/blob/v0.2.0/docs/live-testing.md#the-logical-workflow-arm)):

- an inactive provision on a new 1 GiB virtual disk;
- an inactive memory and processor change;
- a hold placed, enforced through `hmc_invoke_tool` and released;
- one start and an immediate stop;
- a decommission that deletes the owned disk.

It does not cover the `hmcpctl` CLI commands that wrap the same operations.
[What 0.2.0 claims](https://github.com/randomparity/hmcpctl/blob/v0.2.0/docs/compatibility.md#what-020-claims)
maps each operation to its tool. The ledger in
[`docs/capabilities/`](https://github.com/randomparity/hmcpctl/blob/v0.2.0/docs/capabilities/README.md)
is authoritative.

### Known issues

- Most of the catalog is not live-verified at this commit. Of 207 operations, 9 read `current`,
  103 `stale`, 95 `unevidenced`, 0 `failed` and 0 `unrecorded`. The 0.1.0 claims are not
  re-claimed: their evidence is stale, so those operations ship unclaimed.
- `hmc_search_tools` and `hmc_operation_status` are primary tools but are not claimed: no
  release scenario asserts them.
- `provision.lpar` and `lpar.reconfigure` are recorded `partial`, and the claim covers only the
  variants the run exercised:
  - provision rejects positive virtual-slot forms of the physical-I/O slots before any effect;
  - reconfigure's disk and network changes on an activated partition have no native proof.
- The unattended Ubuntu and Rocky installer boot (`install` on `hmc_provision_lpar`, ending
  `boot_started`, ADR 0328) is not claimed. It was observed live before this release but was not
  part of the release window.
- A host-handoff hold binds only this host's hmcpctl front ends, as ADR 0193 states. It does not
  fence the library API, other hosts, the HMC GUI or direct HMC commands. A hold left by a
  consumer stays until it is released.
- `hmc_inspect_lpar`'s `profile_drift` reason still says no read-only partition-profile tool
  exists. `hmc_read_partition_profile` does exist.
- Network boot is not supported by the LPAR power-on operation (#868).
- The shared memory pool tools assume `lshwres -r mempool` field names and a remove form that
  no capture has confirmed (#1245).
- Reads of a system in `Recovery` or `No Connection` are uncaptured (#1290).

### Added

- `hmcpctl --version` (#1950) prints the installed package version and exits 0. It is eager:
  it needs no subcommand, HMC configuration, credentials or network.
- `hmc_update_vnic_policy` and `hmcpctl network update-vnic-policy` (#1858, ADR 0332) change
  one policy field of an existing vNIC: `pvid_priority`, `auto_priority_failover`, `port_vlan_id`
  from 0 while allowed VLAN IDs are `none`, or additions to a finite allowed VLAN or OS MAC list.
  Only modes qualified on HMC V10R3 M1060 are offered; list replacement, removal and `all`/`none`
  clears were refused natively and are not. Each call submits once, always carries the current
  `auto_priority_failover`, and reports submission, readback and preservation separately.
- `hmc_provision_lpar` reports `boot_started` (#1850, ADR 0328): a reference code newer than the
  pre-power-on baseline that is `CA00E105`, partition firmware passing control to the boot image,
  ends the installer boot `boot_started`. Native Ubuntu 26.04.1 and Rocky 9.8 windows on POWER9
  (HMC V10R3 M1060, VIOS 4.1.2.00) both posted it about 130 seconds after power-on and nothing
  after it, so a call's `wait_seconds`, counted from its start, must also cover creation and
  upload; a shorter call ends `needs_attention` and `resume` polls again. `boot_started` still
  means only that the boot image started, not that the installer ran.
- `hmc_prepare_host_handoff` (ADR 0193, ADR 0329): `prepare` places a partition's
  external-management hold for a consumer such as kdive, returning its `hold_id` only to the
  placing agent, and returns a handoff document of observed, declared and unverified facts that
  names what a hold does not fence; `release` drops the hold. Neither writes to the HMC. The
  kdive Tier A contract states that MCP power calls on a held partition need `hold_id` (#1852).
- External-management holds (ADR 0193, ADR 0327): while a partition is held, every
  partition-mutation tool and CLI command that resolves it is refused with `partition_held`
  unless the call presents the hold's `hold_id` (`--hold-id` on the CLI); reads and console
  capture are not refused, and an unreadable store refuses. `hmcpctl holds list` and
  `hmcpctl holds release` manage holds locally. Placing a hold arrives with
  `hmc_prepare_host_handoff` (#1852). The operation store moves to schema 2 in place on first
  open; restart every hmcpctl process after upgrading (#1851).
- `hmc_decommission_lpar` and `hmcpctl lpars decommission` take `storage_cleanup`
  (`--storage-cleanup`): `retain`, the default and the old behaviour, or `delete_owned`. After
  the partition is deleted, `delete_owned` deletes each virtual disk and installer medium the
  operation store records as created for that partition, only when one read of every VIOS
  shows no mapping to another partition, as journaled effects that `resume` reconciles, and
  removes their ledger entries. Physical volumes, repositories and unrecorded storage are always
  retained; an unreadable VIOS retains every owned item. It requires
  `exclusive_writer_window=true` and a policy permitting `hmc_detach_storage_mapping`,
  `hmc_unmount_optical_media`, `hmc_delete_optical_media` and `hmc_delete_virtual_disk` for each
  owning VIOS. The result gains `storage` (`deleted`, `retained` with reasons, `pending`), null
  under `retain` (ADR 0323, #1848).
- `hmc_provision_lpar` runs as one journaled logical operation (ADR 0313): each HMC write is
  recorded before and after it runs, a repeat returns the same operation instead of creating
  a second partition, and `continuation=resume` checks an interrupted write live before
  continuing. `storage.capacity_mib` creates the root disk and records it as owned. The
  client adapter's MAC is recorded. `expected_plan_digest` refuses a request whose fresh
  `hmc_plan_lpar` digest differs. Each write is authorized as its specialist tool
  (ADR 0189). The configuration is saved into a new partition profile named
  `hmcpctl_<12 hex>`, read back by name, and made the partition's default, and power-on
  activates that profile, so the client adapter survives the next activation (#1839, #1840).
- `hmc_provision_lpar` accepts `install` with prepared iso-chain-loader media, `adapters.mac`
  and `boot=deferred` (#1842, ADR 0319). The `iso-chain-media-v1` producer result must match the
  request and the created adapter's MAC field by field; a mismatch refuses the call or ends the
  operation `failed`, and nothing is rebuilt or overwritten. The media is uploaded as
  `hmcpctl_<12 hex>.iso` into the storage VIOS's one media repository only when the download
  matches the bound SHA-256 and size. It is mounted before the profile save, so the saved
  profile carries its adapter. After the default profile is set, the boot order puts the media
  first, and the operation pauses at `ready_to_boot` with the partition powered off. The result's
  `unverified` lists the VIOS copy and the guest's reach to its installer source. `upload_iso`
  gains `expected_sha256` and `expected_size`.
- `hmc_provision_lpar` boots the installer (#1849, ADR 0326): `boot=immediate` with `install` boots
  in the same call, and `continuation=boot` boots a `ready_to_boot` operation. Before power-on the
  run re-checks that the partition is powered off, the media still listed and mapped, the boot
  order and adapter MAC unchanged, and the owned disk its only disk; otherwise it pauses
  `needs_attention` without powering on. It records the newest reference code, activates the saved
  profile once, and reads reference codes every 15 seconds until the call's `wait_seconds` ends. The
  boot-started code set stays empty until native evidence fills it (#1850), so the wait ends
  `needs_attention` with the newer codes it saw, and `resume` polls again without a second
  power-on. `install` now also needs `hmc_power_on_lpar` and `hmc_read_lpar_refcodes`, and
  `continuation=boot` needs `exclusive_writer_window=true`.
- `hmc_provision_lpar` accepts `install` with built media (#1843, ADR 0324). The operator
  names a build entry and its argument template with `HMC_ISO_BUILD_ENTRY` and
  `HMC_ISO_BUILD_ARGUMENTS`; provision runs it without a shell once the client adapter's MAC
  is known, binds its `iso-chain-media-v1` result to that MAC, the request and the operation,
  and then uploads, mounts and pauses at `ready_to_boot` as for prepared media.
  `hmc_plan_lpar` reports `build_entry_unconfigured` when the server cannot build.

- `hmc_load_optical_media` and `hmc_unload_optical_media` (`hmcpctl storage
  load-optical-media` and `unload-optical-media`) change the medium in an LPAR's existing
  virtual optical device without detaching its mapping, through the VIOS `loadopt` and
  `unloadopt` commands. An explicit `release` option, off by default, forces the device free
  of a stale client reservation and writes an `optical-release` audit record (ADR 0317).

- `hmc_reconfigure_lpar` accepts `patch.installer_media: detach` and `patch.boot: root_disk`
  for a partition `hmc_provision_lpar` created (ADR 0321). Detach removes the mapping of the
  installer media that provision recorded, keeping the medium; it needs
  `exclusive_writer_window=true` and `hmc_unmount_optical_media` granted for all targets, and it
  is refused unless the partition is not activated or RMC is active. Boot
  sets the pending boot order to the provision-recorded root disk only. Both are journaled
  effects that resume by a live read (#1844).
- `hmc_reconfigure_lpar` changes an LPAR's processors, memory or partition name as one
  durable logical operation and reports whether each change is `live`, held in the
  `profile`, or `pending_activation` until the default profile is next activated. It writes
  the default profile so a change survives profile activation, never reboots or changes the
  processor mode, refuses live removals unless `allow_disruption` is true, and needs
  `exclusive_writer_window=true` for processors or memory (ADR 0314).

- `hmc_reconfigure_lpar` takes `patch.disks`. `add` creates each virtual disk in a named
  volume group, maps it, records it as owned for decommission, and overwrites the default
  profile with the current configuration so the disk survives a profile activation. The
  profile's earlier content is kept in an `hmcprec-` recovery profile, which the result
  names. An existing disk name is refused, so a disk is never resized. An add is also
  refused while the profile holds pending values, on an activated partition without RMC,
  and on an HMC older than 10.3.1060. `detach` removes one mapping and keeps the disk
  (ADR 0322, #1846).

- `hmc_reconfigure_lpar` takes `patch.networks`. `add` creates a client network adapter on a
  VLAN, with a pinned MAC when given; `remove` deletes the one client network adapter carrying
  a MAC and no other. Both then overwrite the default profile with the current configuration,
  as `disks.add` does, so the change survives a profile activation. A network change is
  refused while the profile holds pending values, on an HMC older than 10.3.1060, and on an
  activated partition unless it is running with RMC active; a removal there also needs
  `allow_disruption` (ADR 0325, #1845).

- Single-backing vNIC creation accepts priority, VLAN and MAC allowlists, automatic
  priority failover and an explicit MAC address through Python, CLI and MCP. Selected
  policy readback is independent of topology verification, including existing-match
  requests that perform no write. A named procedure bounds one create and guarded
  captured-slot cleanup on an existing owned LPAR, with independent read-only
  recovery. Optional policy hardware qualification remains unrun (#1827).

- Running client Ethernet updates through Python, `adapters update-network` and
  `hmc_update_network_adapter` support tagging, VLAN replacement/add/remove,
  QoS priority/disable and VSI values/profile removal. A coordinated writer
  acknowledgement, contained identity and ownership precede one native attempt.
  Independent selected-field and parsed-resource observations remain separate
  from submission. Uncertain CLI outcomes exit nonzero; VSI removal has no
  qualified positive oracle. Standalone ST69 retains the requested change and
  uses read-only recovery. Hardware qualification remains unrun (#1824).

- Client Ethernet creation accepts additional VLANs, allowed OS MAC policies, QoS priority
  and VSI identifiers through Python, CLI and MCP. Independent selected-field readback
  reports verified, mismatched or unavailable metadata. Unverified CLI creation exits
  nonzero and warns against retry. Client-network listings reject missing or partial
  inventory; positively complete empty feeds remain empty lists. ST9 binds cleanup to
  the selected switch and requires positive restoration evidence. Hardware qualification
  remains unrun (#1821).

- LPAR and VIOS creation accept typed boot/start settings with contained power-controller
  authorization and independent required saved/current observations. Raw pending boot text
  preserves printable Unicode/spacing through existing LPAR XML and a separate VIOS CSV
  owner; writes require independent exact readback. Missing evidence blocks completion;
  no clear, retry or activation is implied. These product variants remain unevidenced on
  hardware (#1770).


- Redundant paging-VIOS switchover through `hmc_switch_lpar_paging_vios` and
  `lpars paging-switchover` requires the expected current provider, an explicit
  coordinated writer window, contained configured/runtime redundancy and ownership
  of the consumer and both providers. It attempts once and reports native submission,
  independent effective state and preservation separately. The opt-in ST66 procedure
  keeps restoration separate; no hardware evidence is claimed (#1776).

- Entitled-memory statistics reset through `hmc_reset_lpar_memory_statistics` and
  `lpars memory-statistics-reset` submits once after contained Running shared-memory,
  system AMS and ownership checks. Native completion and independent before/after
  statistics remain separate; reset verification is always unavailable. The opt-in
  ST67 arm has no live evidence, and counter history cannot be restored (#1777).


- LPAR and VIOS creation through CLI/MCP accept eight typed shared-memory and
  saved Active Memory Expansion fields. Shared mode requires an existing pool,
  contained paging providers and independent ownership checks. Saved/current
  configuration verification stops follow-ups on missing evidence without replay.
  Saved AME accepts zero or numeric 1–10 without declaring AIX intent; guest
  compression remains AIX-only runtime guidance, unproven by saved acceptance.
  The new creation variants remain unevidenced on hardware (#1768).

- Native partition GZIP accelerator QoS through `hmc_set_lpar_accelerator_qos`
  and `lpars accelerator-qos` preserves explicit zero and optional native controls.
  Selected-system admission and ownership checks precede one submission; independent
  current/pending readback reports incomplete outcomes without automatic replay.
  Runtime effectiveness and profile persistence remain unverified. The opt-in arm 64
  procedure has offline coverage; hardware contexts remain unevidenced (#1781).

- LPAR and VIOS creation through CLI/MCP accept typed virtual serial adapters
  and an explicit maximum virtual-slot prerequisite. Contained peer ownership,
  one native create and independent saved-profile observations distinguish
  configured, unbound, paired and incomplete outcomes without replay. The
  standalone ST63 procedure remains unevidenced on hardware (#1772).

- Native processor moves through `hmc_move_lpar_processors` and
  `lpars processor-move` support all four dedicated/shared mode pairs with explicit
  count or entitlement inputs. Both endpoints require authorization and independent
  readback; partial or uncertain effects are reported without replay or rollback.
  The opt-in ST61 arm verifies only its declared running shared/shared case when
  executed; no live hardware evidence is claimed by its offline tests (#1779).

- LPAR processor updates and combined modify through CLI/MCP accept sharing
  modes and strict integer `uncapped_weight` values from 0–255, preserving zero
  and omission. Independent configured/current readback determines completion;
  runtime is observed separately. Existing HMC/context guards still apply; new
  variants remain unevidenced on hardware
  ([#1780](https://github.com/randomparity/hmcpctl/issues/1780)).

- Native LPAR processor add/remove/set quantities through `hmc_dlpar_proc(change=...)`
  and `lpars processors` distinguish whole dedicated CPUs/shared virtual processors
  from shared entitlement. Ownership, capacity and state checks precede mutation;
  independent readback reports applied, partial or uncertain outcomes without replay
  (#1778). The opt-in arm 56 has offline coverage; native quantity contexts remain
  unverified on hardware. Existing absolute resource setters retain their behavior.
- LPAR and VIOS creation accept optional `affinity_group_id` as a strict integer
  1–255 or literal `none`, preserving omission. Native creation uses selected-system
  authority and independently verified classic saved-profile configuration. Native
  partition mismatch/unavailability is reported separately; saved or identity uncertainty
  blocks dependent writes without replay. Controller saved proof remains incomplete.
  These observations do not establish current/pending semantics, runtime or placement.
  Opt-in arm 57 exercises serial
  inactive fixtures; affinity hardware evidence remains unrun (#1769).

- LPAR and VIOS creation through CLI/MCP accept optional strict booleans
  `hardware_mem_encryption` and `hardware_mem_expansion`, preserving omission and
  explicit false. Selected-system admission guards native creation; independent
  inactive REST readback compares the named hardware access fields and reports
  uncertain or mismatched outcomes without replay. This establishes access
  availability, not runtime encryption or expansion. Opt-in arm 55 documents one
  owned AIX/Linux true/true fixture; implementation maturity is separate from live
  evidence ([#1771](https://github.com/randomparity/hmcpctl/issues/1771)).

- Native two-target dedicated-memory moves are available through
  `hmc_move_lpar_memory` and `lpars memory-move`, with strict admission and
  authorization for both partitions, independent dual observation, and explicit
  partial/unverified outcomes without automatic replay or compensation (#1775).
  Live hardware contexts remain unevidenced.

- Native LPAR memory add/remove/set quantities and shared I/O entitlement inputs
  are available through `hmc_dlpar_mem(change=...)` and `lpars memory`, with
  guarded admission and independent applied/partial/uncertain readback (#1774).

- Typed secure-boot and keystore policy for LPAR/VIOS creation, reads and updates
  through CLI/MCP (#1765). Strict inline JSON preserves omitted settings and
  explicit false/zero, with selected-system capability/release and ownership
  admission. Signed-update/Linux enables are irreversible; PK bypass skips
  old-key authentication. Readback separates pending from current secure boot
  and reports uncertain outcomes without replay. Configuration proves neither
  guest OS/runtime enforcement nor key readiness; hardware evidence remains
  separate from implementation maturity.

- Typed vTPM creation and inactive updates expose `vtpm_enabled`, `vtpm_version`
  and `vtpm_encryption` for AIX/Linux partitions and VIOS through CLI/MCP.
  Values are admitted against the selected system's advertisements; disabling an
  enabled instance requires separate data-loss acknowledgement. Readback reports
  verified, mismatched or uncertain outcomes without replay or rollback (#1764).
  Opt-in arm 51 exercises one disposable inactive AIX/Linux variant; hardware
  evidence remains separate from implementation maturity.

- Partition creation and reporting configuration expose the five C02 fields in
  their documented contexts, with IBM i admission, explicit false/zero/none,
  ownership guards and verified/uncertain outcomes (#1763). Creation-only
  redundant reporting and update-only IPL remain distinct. Live behavior stays
  unevidenced until commit-bound execution.

- LPAR creation and provisioning accept typed physical-slot/pool and IBM i tagged
  I/O inputs, with explicit HMC-console selection, reused direct SR-IOV declarations,
  fresh relationship checks and native profile verification before application.
  Unknown or partial outcomes stop dependent writes without rollback. Positive
  virtual-slot forms without creation-time adapter linkage remain rejected and
  tracked for #638 reconciliation; hardware evidence is separate (#1773).

- LPAR create/configure supports five typed performance, availability-priority,
  time-reference, simplified-restart and migration flags, with explicit False/0,
  owning authorization and verified/uncertain configuration outcomes (#1762).
  Live coverage remains separate from implementation.

- Saved LPAR and VIOS profile CLI/MCP lifecycle operations provide contained reads,
  typed ETag updates, current-configuration saves with verified retained recovery,
  default selection and guarded deletion. Outcomes separate requested changes,
  preservation drift and execution uncertainty; native product verification is
  not yet run (#1724).

- System-profile CLI and MCP operations bind complete membership, authorize every
  member, and reconcile create, rename/replacement, delete, validation and activation
  outcomes. Activation exposes bounded profile witnesses and explicit uncertainty;
  native product verification remains unrun (#1725).


- `HMC_CERT_FINGERPRINT` (TOML `cert_fingerprint`, `--cert-fingerprint`) trusts an HMC whose
  certificate has the given SHA-256 fingerprint, so a self-signed HMC can be verified without
  a CA bundle. It takes effect with `HMC_VERIFY_SSL=true`, yields only to `HMC_CA_BUNDLE`, and
  refuses a mismatched certificate before any request is sent. Each trusted connection emits
  a `tls-fingerprint-verified` audit record (#1614, ADR 0224).

- SSH dispatch accepts the secret values a command carries and redacts them from
  timeout, connection, process-failure and SSH-library log text; `-i` record refusals
  can omit a secret attribute's value. No operation uses it yet (#655).

- `HMCClient.list_quick_all` fetches `/rest/api/uom/{Type}/quick/All`, or the
  `ManagedSystem/{uuid}/{Child}/quick/All` child form, as one JSON array. No caller
  uses it yet (#244).

- Profile backup artifacts have bounded CLI/MCP listing and exact-name deletion
  with fresh readback. Restore adds explicit keystore-error handling while retaining
  warning output, existing ownership/audit and initialization denial (#1726).
  Failed jobs also retain the HMC's lowercase `errorData` diagnostic spelling.

- Existing-code baseline reconciles all registered operation maturity and automated-test
  links, retaining explicit native gaps and historical failures without promotion (#635).

- Migration and remote-restart workflow verification records bounded implementation
  scope, endpoint/failure assertions and explicit unrun native obligations (#631).

- Offline POWER9 progress-code lookup and 2,202 independently written definitions,
  with public IBM page/code provenance. CLI, MCP and partition inspection reference-code
  rows carry definitions and explicit unknowns while preserving raw codes (#1690).

- Bare-CEC live testing exercises the installed CLI state, reference-code and job-show
  paths with separate asserted CLI observations. Release-window reports state CLI
  coverage or gaps for each claim; v0.1.0 remains MCP-only evidence (#1477).

- Run an explicitly authorized release window with `scripts/run_release_window.py`,
  composing named arms, recovery, strict baselines, private evidence and local promotion;
  dry-run derives the claimed arms without hardware access (#1513).

- Promote completed live-window sidecars with `scripts/promote_live_observations.py`,
  producing a new local branch with validated catalog, release snapshot, packaged
  projection and generated tool documentation; raw results stay uncommitted. Validated,
  unclaimed observations without existing catalog records are reported and omitted (#1512).

- `scripts/check_capability_inventory.py --require-current FILE` gates a release
  on its validated claimed operations, naming non-current evidence and applying
  candidate closure and 90-day age checks without blocking on unclaimed states (#1478).

- Retain release claimed operations with their live-test arms and scenarios, beginning
  with v0.1.0; `just capability-inventory` validates every retained set (#1511).

- `scripts/live_test_baseline.py` captures private, read-only live-window baselines
  and compares independent before/after state, including explicitly selected VIOS
  mappings and volume-group volumes (#1479).

### Changed

- **Breaking:** `hmc_power_on_vios` and `hmc_list_vios_backups` accept an optional keyword-only
  `system_name_or_uuid` that scopes the VIOS lookup to one managed system, and both now declare
  it as a `managed_system` target selector, as `hmc_power_off_vios` already did (#1947). An access
  policy that grants either tool with `targets` constraining only `vios` no longer compiles:
  add a `managed_system` constraint, or use `targets = "all-targets"`. Under a grant with a
  `managed_system` constraint, a call that omits `system_name_or_uuid` is denied
  `target-selector-absent`, so callers must pass it. A policy with the new constraint is refused
  by earlier releases, so update the policy and the server together.
- **Breaking:** an MCP server's `tools/list` carries only the eleven primary tools the access
  policy admits (ADR 0330, carrying out ADR 0189 Decision 4). Every other permitted tool is found
  with `hmc_search_tools` and called by name or through `hmc_invoke_tool`, under unchanged
  validation and authorization. The server instructions now describe the primary tools. A policy
  that withholds `hmc_invoke_tool`, such as an `effects = ["read"]` grant, reaches specialists only
  by a direct call of their names; see [Tool search and invocation](docs/mcp-server.md#tool-search-and-invocation).
- **Breaking:** `hmc_decommission_lpar` requires `request_id`, and `hmcpctl lpars
  decommission` requires `--request-id`, with no compatibility path (ADR 0320). The decommission
  runs as one journaled logical operation: a repeat returns the same operation and never powers
  off, detaches or deletes twice, and a failed step pauses the operation `needs_attention` for
  `continuation=resume` or `abandon` instead of returning a partial result. The tool's result
  gains `operation` (null for a dry run, which records nothing). `ownership_override`,
  `immediate`, `timeout_seconds` and `poll_interval` default to null in the tool schema so a
  continuation can omit them; a new request still uses false, false, 300 and 5. A table grant
  still bounds the tool, but a continuation under one must repeat both selectors. `hmcpctl lpars
  decommission` is refused while another process holds the ADR 0190 execution lock (#1847).
- **Breaking:** `hmc_provision_lpar` requires `request_id`, and `hmcpctl lpars provision`
  requires `--request-id`, with no compatibility path. The tool's result gains `operation`,
  a clean run ends `configured` only after the saved profile reads back, and a later step's
  error pauses the operation
  `needs_attention` instead of returning a partial result. The ownership stamp is required:
  a stamp that does not land makes the operation `failed`. Steps gain `stamp`, and the
  `create` step reports only the UUID and name. `affinity_assessment` without `power_on` is
  refused. A policy must now permit the specialist tools whose writes a provision performs.
  `hmcpctl lpars provision` is refused while another process holds the ADR 0190 execution
  lock, such as an MCP server that has started a logical operation (#1839).
- **Breaking:** `hmc_provision_lpar` requires `exclusive_writer_window=true`, and
  `hmcpctl lpars provision` requires `--exclusive-writer-window`, except for a dry run or an
  abandon, because it writes a partition profile. The tool is now `destructive`, so a policy
  that permits only `mutate` no longer admits it, and a policy must also permit
  `hmc_save_current_partition_profile` and `hmc_set_default_partition_profile`. Provision
  refuses an HMC older than 10.3.1060 before recording anything. The new partition's default
  profile is the saved `hmcpctl_…` profile; the `default_profile` it was created with is kept
  (#1840).

- Builds derive the package version from Git tags with `hatch-vcs`: a release tag `vX.Y.Z`
  builds `X.Y.Z`, and every other commit builds `X.Y.(Z+1).devN+g<sha>`, so a development
  build no longer reports the last release's version. Building a tree without Git metadata
  needs `SETUPTOOLS_SCM_PRETEND_VERSION_FOR_HMCPCTL` (#1471, ADR 0250).
- **Breaking:** unscoped `hmc_list_lpars` and `lpar list --json` read one
  `LogicalPartition/quick/All` request when every managed system is `operating` or
  `power off`. Those entries have null `title`/`link` and carry the partition summary as
  `Resource` (`RMCState`, numeric `PartitionID`, no nested configuration), and powered-off
  systems' partitions are listed. Other fleets keep the per-system read, as does a failed
  bulk read, which warns with its HTTP status or failure class (ADR 0248, #1731).

- The HTTP 500 "Nested path contains null property" errors from a managed-system read by UUID
  and from the management-console read now name an `X-HMC-Schema-Version` pin as the likely
  cause and tell the operator to unset `HMC_SCHEMA_VERSION`, instead of advising a firmware
  update (#1648).

- Release and live-testing runbooks now use the authorized release-window command,
  claimed-set gate and tag-time snapshot validation, with explicit recovery and
  promotion review. Ordinary development needs no live rerun (#1514).

- Round2 live testing preserves the configured partition and disk while provisioning
  temporary owned fixtures. Recovery independently compares a fresh system/VIOS baseline
  and original partition properties; missing legacy witnesses fail closed (#1513).

- The `app` extra now pins `fastmcp-slim[server]==4.0.10`, up from 4.0.3; `mcp` and `mcp-types`
  stay at 2.2.0 (#1539).
- Generated tool-reference verification retains the last release’s state regardless of the
  rendering date, with a regression check spanning more than 90 days (#1509).
- CLI and MCP capability discovery retain the last release’s verification state, initially
  v0.1.0, without runtime age decay. Ordinary capability metadata regeneration combines current
  catalog structure with the committed release snapshot; explicit `--release` inventory and
  artifact checks detect candidate closure drift (#1508).
- `hmc_provision_lpar` and `hmcpctl lpars provision` write each dedicated PCIe slot
  (`assignments.dedicated`) into the `hmcpctl_…` profile they save, after its readback and
  before it becomes the default, so the partition activated from it owns the slot unless
  another partition takes it first; this addresses the 0.1.0 known issue (#1390). A slot
  missing from the inventory, owned, or listed by a profile is refused before any write. A dedicated item must name `default_profile`, the
  profile the create writes; any other name is refused before any HMC call. The write runs as
  `hmc_assign_dedicated_pcie_slot`, which the policy must permit, and its steps report after
  `profile_readback` (ADR 0318, #1841).
- `hmc_remove_memory_pool` and `hmcpctl memory-pools remove` no longer take a pool name. A
  managed system has at most one shared memory pool, so the remove now sends the documented
  `chhwres -r mempool -m <system> -o r`. It refuses when the system has no pool, and when any
  partition or profile does not report `mem_mode=ded` (#1245).
- `hmc_create_lpar`'s duplicate-name check and read-back, and `hmc_provision_lpar`'s duplicate-name
  check, read the target managed system instead of searching the HMC, so they refuse before any
  write when the target cannot be read. A partition of the same name on another managed system no
  longer blocks the create. An unscoped lookup of such a name reports the ambiguity, except while
  one of the two systems cannot be read, when it finds the other; pass the system selector (#1309).
- `hmcpctl.documents` no longer re-exports its builders: import each from its owning submodule.
  The logon document builder is now in `hmcpctl.documents.logon` and the RemoteAccess builders
  in `hmcpctl.documents.remote_access`; `hmcpctl.documents.access` keeps the UserProfile builder.
  A change to the UserProfile builder no longer marks every operation's live verification
  stale, only those of the operations that import it (#1495).

### Fixed

- A failed PCM metrics fetch (#1958) keeps the HMC `Message` and reason code in its error, with
  any echoed session credential redacted. The response body was cut to 500 characters before
  sanitizing, which withheld the roughly 1.1 KB PCM 403 and 404 bodies whole.
- `HMC_CA_BUNDLE` (#1935, ADR 0223) is loaded into a TLS context instead of being handed to httpx as a path, so constructing a client no longer emits httpx's `verify=<str>` `DeprecationWarning`. An unreadable or invalid bundle now fails with a message naming the setting, the path and the fix, and a directory path, which httpx used to treat as a hashed-certificate directory, is now refused: `HMC_CA_BUNDLE` takes a PEM file (use `SSL_CERT_DIR` for a directory).
- A REST request sent after nearly 5 seconds without one, such as the first after a run of SSH
  commands, no longer intermittently fails with `Server disconnected without sending a response`
  (#1926). HMCs close an idle connection about 5 seconds after their last response, and the client
  kept it pooled for the same 5 seconds, so it could reuse a connection the HMC was closing. The
  client now drops an idle connection after 1 second; requests are still sent once.
- `hmc_provision_lpar` with `power_on=false` now applies its saved `hmcpctl_` profile without
  activating the partition (#1854, ADR 0331). Before, the partition's last-activated profile stayed
  the creation profile, so `hmc_reconfigure_lpar` refused it under ADR 0314 Decision 2. A native
  run found this. `hmc_reconfigure_lpar`'s description now states that refusal.
- `report utilization` refuses to run while `HMC_CA_BUNDLE` or `HMC_TRUST_SYSTEM_STORE` is
  exported, as it already does for the other per-profile overrides. An exported value overrode
  every profile's own TLS trust setting, so profiles signed by a different CA failed as
  per-profile survey errors (#1743).

- The opt-in VIOS boot-source diagnostic verifies configured resources from the
  unique contained saved default profile while preserving inactive current resource
  observations and strict snapshot equality. Uninitialized current placeholders no
  longer prevent its first boot-source observation; live qualification remains
  unproven (#1770).

- `HMC_AGENT_ID` help text and the config schema now list every character `agent_id`
  refuses, including `/`, `:` and space; the text is built from the validator's own
  table so the two cannot drift (#1476, thanks to @KeuqS for the approach in #1485).

- Migration authorizes and submits the partition UUID selected for validation,
  preventing a reassigned partition name from selecting another partition (#631).

- A failed vSCSI or virtual-optical mapping create no longer says that `list-mappings` does not
  show a leftover VIOS server adapter. A partition-scoped listing omits it, an unscoped one
  shows it with no identity, and `hmc_list_optical_mappings` never shows it. The note still
  points at the `lshwres` server-adapter listing (#1537).
- `hmc_create_lpar` and `hmc_provision_lpar` refuse promptly when the target managed system is not
  operating. Their name check, and every listing or lookup that finds a system's partition or VIOS
  feed empty, now reads the system's `State` from `ManagedSystem/quick/All` instead of
  `ManagedSystem/{uuid}`, which can stall for a system with no connection until `HMC_TIMEOUT`. The
  error names the system, its `State` and any non-blank `StateDetail` (it no longer carries
  `DetailedState`), and asks you to retry when the system reconnects (#1500).
- A managed system given by name is resolved from `ManagedSystem/quick/All` instead of the
  `SystemName` search, and an ambiguous LPAR or VIOS name without a managed-system selector finds
  each candidate's system from `quick/All` and reads only the operating systems. Both stalled for
  minutes on an HMC with a system in `No Connection`. A candidate found on no operating system
  now names the systems that were not read (#1501).
- Tools that turn a managed-system UUID into its name for an HMC CLI command, or for the LPAR
  ownership check, read it from `ManagedSystem/quick/All` instead of `ManagedSystem/{uuid}`,
  which stalled for a system in `No Connection` (#1501).
- Fleet health, the capacity report and placement, the utilization report, and the
  owning-system search a DLPAR or power operation runs without a managed-system selector take
  their systems from `ManagedSystem/quick/All` instead of the full `ManagedSystem` feed, which
  stalled for minutes while a system was in `No Connection`. The owning-system search names a
  frame that refuses its partitions with its state. Capacity and utilization do not read a
  system that is not operating: capacity leaves it out, and the utilization report lists it
  with every figure unknown and a gap naming its state (#1501).
- `hmc_list_systems`, `hmc_get_system`, `systems list` and `systems show` take their systems from
  `ManagedSystem/quick/All`. They read a system's full entry only while it is operating. A system
  that is not operating, for example in `No Connection`, still appears, with a partial entry: its
  `UUID`, and `SystemName`, `State` and `StateDetail` under `Resource`. The `state` filter matches
  `State` exactly instead of calling the HMC's `State` search. `hmc_inventory` and
  `hmc_plan_lpar` find their systems the same way. `hmc_system_summary`, `hmc_backup_vios` with a
  system UUID, and snapshot capture refuse a system that is not operating at once, naming its
  state, instead of waiting for its entry to time out (#1501).
- A partition or VIOS name lookup without a managed-system selector no longer reports a name as
  not found while a managed system cannot be read. The HMC-wide name search answers "not found"
  for a partition on a system in `No Connection`, so a miss now reads the managed-system summary
  and, when any system is not `operating`, fails with an error naming those systems and asking for
  a system selector. When every system operates, not-found is unchanged. This resolves the 0.1.0
  known issue (#1309).
- `hmc_list_lpars`, `hmc_list_vios` and `hmc_list_lpar_ownership` without a system no longer hang
  while a managed system is in `No Connection`: they take the system list from the managed-system
  summary rather than the full managed-system feed, which times out there. An unreadable system's
  `detailed_state` now comes from that summary (#1309).
- `hmc_list_memory_pools` no longer documents pool row field names that no capture has
  confirmed (#1245).
- Creating an HMC user with `remote_user_id` no longer fails with REST0001 on V10R3: the
  `UserProfile` document now sends `RemoteUserID` where the HMC's schema expects it, before
  `AssociatedTaskRole` (#1414). A modify builds the same document; only the create was run live.
- Creating an HMC user without a description no longer fails with REST0344 on V10R3: the create
  now describes the user as `HMC User`, the HMC's own default (#1414). Modifying a user without a
  description still leaves it unchanged.
- `hmc_read_lpar_refcodes` no longer describes an unknown partition as believed to return an
  empty list: the HMC refuses it with `HSCL8012` and the tool raises, as the live probe showed
  (#1475).

### Security

- HMC error diagnostics no longer carry the session cookie or `X-API-Session` token the HMC echoes
  in its error bodies (#1884, ADR 0369). `HMCError` text and `HMCError.body` keep only the
  error's `ReasonCode` and `Message`, with those credentials and their echoes replaced by
  `<redacted>`; `.body` is that sanitized document, not the received text. A body that is not
  XML, or was cut before raising, is reported only by its length.
- `HMCError` also redacts a credential whose header name is given as an attribute value or as
  `Name`/`Value` text with an affix, such as `Set_Cookie`, `Session-Cookie` or
  `X-API-Session-Token` (#1957).

## [0.1.0] - 2026-10-12

First tagged release of `hmcpctl`: a CLI, an MCP server and a Python library for the IBM HMC.
It is scoped to two paths. The first is the Tier A contract a kdive host provider relies on to
adopt an existing partition: power, state readback, console capture and job polling
([kdive Tier A contract](https://github.com/randomparity/hmcpctl/blob/v0.1.0/docs/kdive-tier-a-contract.md)). The second is the Tier B bare-CEC
path, which creates an LPAR, gives it a dedicated PCIe slot, activates it and deletes it
([bare-CEC LPAR recipe](https://github.com/randomparity/hmcpctl/blob/v0.1.0/docs/recipes/bare-cec-lpar.md)). The stable Python API is the
six-name `hmcpctl.api` facade of ADR 0118. Every other module is a pre-release domain API. The
pre-release development history is in the git history, not in this file.

### Verified

These 15 operations passed a live run on HMC V10R3 M1060 managing a POWER9 system, and the
verification ledger reads `current` for each at the release commit:

- `system.get`
- `lpar.get`, `lpar.get_state`, `lpar.summary`
- `lpar.power_on`, `lpar.power_off`
- `lpar.capture_console`, `lpar.list_refcodes`
- `lpar.create`, `lpar.delete`
- `job.get`, `job.wait`
- `pcie.list_dedicated_slots`, `pcie.assign_dedicated_slot`, `pcie.unassign_dedicated_slot`

The claim covers the MCP tools the run called and what it asserted. It does not cover the
`hmcpctl` CLI commands that wrap the same operations, and power-off, for example, was verified
for delayed and immediate shutdown only.
[What 0.1.0 supports](https://github.com/randomparity/hmcpctl/blob/v0.1.0/docs/compatibility.md#what-010-supports) maps each operation to its
tool. `just verification-report` prints every operation's current state, and
[`docs/capabilities/`](https://github.com/randomparity/hmcpctl/blob/v0.1.0/docs/capabilities/README.md) holds the ledger, which is authoritative.

### Known issues

- Most of the catalog is not live-verified at this commit. Of 163 operations, 17 read
  `current`, 90 `stale`, 39 `unevidenced` and 17 `unrecorded`. The two `current` operations
  outside the list above are not claimed. The ledger is authoritative for each operation.
- The logical LPAR workflow tools (`hmc_inventory`, `hmc_plan_lpar`, `hmc_power_lpar`,
  `hmc_inspect_lpar`, `hmc_operation_status`, `hmc_search_tools`, `hmc_invoke_tool`) ship
  without verification. Their workflow is the 0.2.0 target (#1215).
- HMC V11 and POWER11 are not verified for this release. Some SR-IOV inventory reads are
  admitted on captured V11R2 systems (ADR 0183), but no claimed operation was exercised there.
- `hmc_provision_lpar` with a dedicated PCIe slot fails live. The slot is written into the new
  partition's profile, but provisioning powers on the current configuration, so the running
  partition does not own the slot. How provisioning should activate is undecided (#1390).
- Network boot is not supported by the LPAR power-on operation (#868).
- `hmc_read_lpar_refcodes`' description says an unknown partition is believed to return an
  empty list. It raises an error instead, as #893 established.
- A name lookup without a managed-system selector uses the HMC-wide search, which may stall,
  or report a partition as not found, while a managed system is in `No Connection` (#1309).
  Passing the system selector avoids it for reads. `hmc_create_lpar`'s and
  `hmc_provision_lpar`'s duplicate-name check and read-back search HMC-wide regardless. Reads
  of a system in `Recovery` or `No Connection` are otherwise uncaptured (#1290).
- A failed storage-mapping create can leave an unmapped VIOS server adapter that
  `storage list-mappings` does not show. Compare the VIOS's virtual SCSI server adapters with
  its mappings after such a failure (#1250).
- The shared memory pool tools assume `lshwres -r mempool` field names and a remove form that
  no capture has confirmed (#1245).
- Setting `remote_user_id` on an HMC user writes facets that no capture has confirmed, so the
  HMC may refuse the request (#1414).
- Builds report the static version `0.1.0` regardless of commit; git-derived dev versions are
  planned (#1471).

[unreleased]: https://github.com/randomparity/hmcpctl/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/randomparity/hmcpctl/releases/tag/v0.3.0
[0.2.0]: https://github.com/randomparity/hmcpctl/releases/tag/v0.2.0
[0.1.0]: https://github.com/randomparity/hmcpctl/releases/tag/v0.1.0
