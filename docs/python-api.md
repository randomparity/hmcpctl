# Python library

[Documentation index](index.md)

Until the first project release on PyPI, pin a [release tag](../README.md#install) in
your project's dependencies. To install from a local checkout into your application's
virtual environment:

```bash
uv pip install /path/to/hmcpctl
```

From the first project release on PyPI, install the library into a virtual environment with
`pip install hmcpctl`. For the CLI and MCP server in that environment, use
`pip install 'hmcpctl[app]'`. For a standalone command, use `uv tool install 'hmcpctl[app]'`.

The bare package includes the Python facade. The `app` extra is needed
only for the CLI and MCP server. Configure the
[HMC environment variables](environment-variables.md) before connecting.

## Stable connection API

`hmcpctl.api` supports six connection exports and 19 read operations, plus
13 lifecycle mutations and eight installation and power operations. All 40
operations share the caller’s client. Their types and exceptions are part of
the supported API. The connection exports are `HMCClient`, `HMCConfig`,
`ConfigError`, `HMCError`, `HMCTransportError`, and
`TLSVerificationDisabledWarning`. Entering the client’s async context authenticates
automatically, and exiting it logs off and closes the transport.

```python
import asyncio

from hmcpctl.api import HMCClient, HMCConfig


async def main() -> None:
    async with HMCClient(HMCConfig()) as hmc:
        assert hmc.is_logged_on


asyncio.run(main())
```

Only `HMCClient.__init__`, `__aenter__`, `__aexit__`, `is_logged_on`, `logon`,
and `logoff` are stable client lifecycle members. Inherited REST methods are
callable but unsupported. The distribution ships a PEP 561 `py.typed` marker,
so type checkers read this contract's annotations.

## Inventory and job reads

Pass your authenticated client to each coroutine. Read operations leave the session
open and use its configured HMC. The public results have typed fields. Raw vendor
payloads can vary by firmware.

```python
from hmcpctl.api import fetch_capacity_report, list_lpars

async with HMCClient(HMCConfig()) as hmc:
    capacity = await fetch_capacity_report(hmc)
    fleet = await list_lpars(hmc)
    for system in fleet.unreadable_systems:
        print(f"Skipped {system.system_uuid!a} {system.state!a}")
    for partition in fleet.entries:
        print(f"{partition.system_uuid!a} {partition.uuid!a} {partition.state!a}")
```

| Observation | Supported functions in `hmcpctl.api` |
| --- | --- |
| Systems and capacity | `list_systems`, `get_system`, `fetch_capacity_report` |
| Partitions and VIOS | `list_lpars`, `get_lpar`, `get_lpar_state`, `list_vios` |
| Ownership and boot | `list_lpar_ownership`, `get_lpar_description`, `list_lpar_refcodes`, `read_lpar_boot_order` |
| Storage and optical media | `list_volume_groups`, `list_optical_media`, `list_optical_mappings` |
| Virtual switches | `list_virtual_switches` |
| SR-IOV | `list_sriov_adapters`, `list_sriov_logical_ports` |
| Persisted jobs | `get_job`, `wait_for_job` |

Check `result.capability` before using an SR-IOV inventory. On an unsupported
[firmware and system pair](adr/0183-sriov-read-envelope-from-captures.md), read
`result.unavailable_reason`. Only `"available"` with empty `items` establishes
that the listing had no matches. Dedicated adapters have no adapter ID.

Pass a listed adapter ID to `await list_sriov_logical_ports(hmc, system, adapter_id)`.
Configured and unconfigured observations can have unknown fields. A missing owner,
capacity or physical parent does not establish that a port is free. If a physical
filter could hide a port whose parent is unknown, the read raises `HMCCLIError`.
Repeat without the physical filter to inspect unresolved rows. Contradictory
identities and blank SSH listings also raise `HMCCLIError`.

The storage reads accept a VIOS name or UUID and an optional managed system.
For `list_optical_media`, `vg_uuid` accepts either a name or UUID on that VIOS.
Disk and image sizes use MiB. Group capacity and free space use GiB.
`VolumeGroup.disks is None` means disk inventory was unavailable. Only an empty
tuple confirms a group has no virtual disks.

Optical mappings include loaded drives, optionally filtered to one client after
checking the whole group. A missing repository, incomplete mapping collection
or ambiguous switch identity raises `HMCError`. Refresh the inventory before
relying on absence. The CLI and MCP use the same response checks.

`list_systems` and `fetch_capacity_report` accept up to 100 managed-system
summaries per HMC. More than 100 raises `HMCError` before filtering or follow-up
requests. Neither operation truncates results. Exact `get_system` lookups still work.
The limit bounds the work one response can trigger and leaves headroom above
[IBM’s documented maximum of 48 systems on V10 R3 M1050](https://www.ibm.com/support/pages/hmc-performance-scale-maximum-supported-systems-and-partitions).
Revisit the limit when supported HMC versions change. For a fleet spanning HMCs,
the application counts distinct systems across all accessible consoles and sets
its own fleet-wide policy.

Check `unreadable_systems` before drawing conclusions from an empty fleet listing.
A partial system snapshot or an omitted system can have a missing or invalid
UUID. In that case the typed `uuid` or `system_uuid` is `None`. Skip the row or
stop before making an identity-dependent call. Passing `None` as an optional
system selector can request every system on the supplied HMC. Never use the
raw value as a selector.

For a partition detail, only `profile_source == "ok"` identifies a verified default
profile. SR-IOV, partition description and reference code reads each limit
combined standard output and error to 1 MiB per command. An overrun raises
`HMCCLIError` and returns no partial result.

The facade rejects DTDs and namespace URIs longer than 256 characters in
observed XML. Each document allows up to 1,048,576 characters across distinct
expanded element and attribute names, including the namespace and braces.
Repeated names count once. The parser checks the limits before expanding
namespaces, independently of the transport byte limit. The longest namespace
URI in the parseable tokenized REST fixtures was 69 characters and the largest
distinct name total was 43,296.
The shared error parser withholds diagnostics that exceed either limit and
preserves the HTTP status.

To resume a wait, retain the original HMC association, job ID and optional href together.
On an authenticated client for that HMC, call
`await wait_for_job(hmc, job_id, job_href=job_href)`. Check `found`, compare
the returned ID with the original, then check `timed_out`, `status` and `error`.
A missing job, a timeout or a mismatched ID requires reconciliation before retrying
a change. Cancelling the wait leaves the remote job and the caller's session intact.
See [ADR 0093](adr/0093-cross-process-job-polling-contract.md).

## Lifecycle mutations

These 13 coroutines act on the supplied authenticated client. Retain the HMC connection
identity, system and partition UUIDs, intended resources and any returned job before
continuing. Use one client serially. Cancellation, a lost response or a failed follow-up
can leave a change in place. Reconcile against the original target before another write.
Stop for operator review if the observations cannot distinguish the original resource
from a replacement.

### Partitions and devices

- `create_lpar` accepts `LparCreation` and `LparPcieAssignments`. Keep the original
  `lpar_uuid` even when stamping or a PCIe step fails. Check `resource_created`,
  `ownership_stamped`, `workflow_completed`, `steps` and `warnings` separately. CLI
  allocation or an ambiguous reply can leave the UUID unknown. A same-name lookup
  alone cannot recover it. A required stamp can fail by exception after allocation.
  Check `get_lpar` again before relying on a contained default profile.
- The ownership guard reads the current description using the supplied client's
  credentials and checks its owner against `hmc.config.agent_id`. An unowned partition
  is eligible. A foreign or malformed ownership stamp blocks mutation. The optional
  caller token helps correlate intent and grants no authority. Use `ownership_override=True`
  only with operator approval on functions exposing that argument.
  `set_lpar_ownership_description` preserves the current stamp and caller prefix
  for plain text. A complete stamp can hand over ownership. An override writes
  the entire field. Confirm the full description after a handover.
- `set_lpar_processors` and `set_lpar_memory` accept `LparResources`. Re-read after
  an ETag conflict and rebuild the requested edit. For processor sharing and pool
  changes inspect `sharing.workflow_completed` and the separate submission,
  configuration, runtime and pool observations. Matching configuration after an
  uncertain submission cannot prove what caused the match. `change_location` describes
  profile synchronization. Verify saved settings and guest effects independently.
- `add_network_adapter` accepts a `ClientNetworkAdapterSpec`. Compare the independent
  `adapter` identity and any `creation_verification` fields with the intended values.
  A missing identity or incomplete readback requires reconciliation.
  `assign_sriov_logical_port` and `unassign_sriov_logical_port` take an exact
  `InventorySelector` and profile name. Supply a decimal capacity percentage on
  assignment. Check effective state and profile state separately, including the
  result carried by `SriovLogicalPortPartialError`.
- `delete_lpar` requires an inactive partition. Retain the returned UUID. To prove
  absence, call `get_lpar(hmc, original_uuid)` **without system scope** on the
  original HMC and require `HMCError.status_code == 404`. An empty body, missing
  inventory row or name lookup cannot establish deletion.

### Storage

Serialize all writers to a volume group through the edit and readback. Firmware
can ignore `If-Match`. Keep your own record of disk ownership. The partition stamp
does not protect an unattached disk.

- `create_virtual_disk` takes a fresh name and a positive whole GiB expressed in
  MiB. Check the complete `list_volume_groups` disk inventory for the exact group,
  name, device identity and expected size. A `disks` value of `None` means unavailable.
- `map_storage` binds a `VirtualDisk` or `PhysicalVolume` to an authorized client on
  the same system. Confirm the VIOS, client, backing and target independently before
  reuse. Stop for operator inspection if the available reads cannot show that binding.
- `detach_storage_mapping` selects an exact `server-adapter/target-device` pair
  and authorizes its client. `delete_virtual_disk` checks references before removing
  one disk. With no job these two calls require a fresh absence observation before
  returning. The mapping and its backing disk have separate lifetimes.

For all four calls, a returned `result.job` means acceptance. Retain
`JobHandle(result.job.job_id, result.job.job_href)` with the connection identity,
wait explicitly and check the original resource again before dependent destruction.
An asynchronous change without usable identity or the required removal proof raises
`HMCOperationError`. Never make a second submission to discover the first outcome.

### Saving current configuration

`save_current_partition_profile` requires HMC 10.3.1060 or later and a fresh name
on a logical partition. Coordinate all partition, profile and system-profile writers
from assembly through activation. Passing `exclusive_writer_window=True`
acknowledges that coordination. The library acquires no lock.

1. Record the intended configuration and fresh name. Submit once with
   `phase="submit"`. The function rechecks ownership and name availability,
   leaves default and sync settings alone and returns without polling.
2. Persist `result.job` with the exact HMC, target UUIDs and name. For a known
   handle, use `wait_for_job` explicitly and check the returned identity and status.
   An unknown submission allows read-only reconciliation. Without a handle,
   name visibility alone cannot prove execution.
3. Call the same function with `phase="verify"`, the original handle as `job`,
   the original selectors and the writer acknowledgement. It performs bounded
   reads. Check for `execution == "completed"`, `verification == "verified"` and
   a populated `profile`. Inspect `mismatched_fields`, `unavailable_fields` and
   diagnostics on a stop. A pending job, stale handle or incomplete predicate
   gives no authority to repeat the save.
4. Before selecting the profile UUID, independently check the observed live
   Ethernet, disk and optical identities against your recorded intent again.
   The library compares saved settings to live configuration and checks for
   drift. Only the caller can establish that those resources are the ones intended.

## Installation and power

### Preparing installation media

- `upload_iso` downloads an allowlisted URL and checks the optional `expected_sha256`
  and `expected_size` before uploading. A successful result includes the downloaded
  byte count and digest and confirms the name was visible in the chosen repository.
  Keep your own ownership record. A visible name cannot prove remote contents.
  A web File release error can follow a successful import. Check exception notes.
  If the transfer outcome is lost, an import may still appear after an absence
  check. Stop for operator reconciliation before replacing or deleting media.
- `mount_optical_media` and `unmount_optical_media` check ownership of the selected
  partition on the VIOS system. Confirm the exact client, media and target through
  `list_optical_mappings` after mounting, even for a synchronous acknowledgement.
  Unmounting leaves the image in the repository.
- `delete_optical_media` checks all VIOS mappings for references before removing
  the selected image. Coordinate mapping and repository writers through readback.
  The caller must establish that it owns the image. The partition stamp alone
  cannot establish this.

For each mapping change or deletion, persist any returned job and wait explicitly.
Check the original binding or absence before proceeding. An unmount or deletion
that returns without a job includes a fresh absence check. If neither a valid job
nor the required proof is available, `HMCOperationError` calls for reconciliation.

### Boot selection and job submission

`set_lpar_boot_order` accepts a list of device paths or a raw `boot_string` for
AIX/Linux. It verifies the pending order after a conditional update. Check profile
persistence and the eventual boot separately.

`power_on_lpar` and `power_off_lpar` apply the configured
`authorize_power_operations` guard. Inspect `PowerSubmission.warnings`. Ordinary
activation can return `already_in_state=True` and no job. Force can submit again
even on an active partition. Omit the profile UUID to use current configuration.
For network boot supply `PowerOnActivation` with a contained profile and `Netboot`
coordinates. An inactive AIX/Linux partition and an allowlisted server are required.
The adapter waits for device discovery before submitting PowerOn. Discovery
failure or cancellation stops activation at that step.

Keep the returned `JobHandle` with the HMC and target identity. Resume the wait
on that HMC with `await wait_for_job(hmc, handle.job_id, job_href=handle.job_href)`.
Verify the job outcome as described above and recheck `get_lpar_state`. Activation
cannot prove guest readiness. A repeat of a restart or dump can have another
effect. Never escalate to immediate shutdown on a timeout.

### Passive console capture

`capture_lpar_console_by_selector` takes duration, byte and idle limits. It sends
no guest input. A busy console raises `ConsoleHeldError`. Callback exceptions and
ordinary cancellation propagate after release handling. With `stop_on_cancel=True`,
cancellation during collection returns the bytes captured so far with
`stop_reason="interrupted"`. Check `error` and `released` independently. A false
release flag requires reconciliation. Never take over another holder's session.
Treat captured bytes as sensitive.

## TLS default warning

When `HMCClient(HMCConfig())` takes `HMC_VERIFY_SSL=false` from the field default,
client construction emits `HMCVerifySSLDefaultWarning` to flag the change to
`true` planned for 1.0. See
[ADR 0224](adr/0224-cert-fingerprint-and-verify-ssl-default-migration.md).

To suppress this category, install the filter before constructing the client.

```python
import warnings

from hmcpctl.client.core import HMCVerifySSLDefaultWarning

warnings.filterwarnings("ignore", category=HMCVerifySSLDefaultWarning)
```

## Domain operations

Direct imports from domain modules have a separate contract.
They remain available for pre-release consumers that explicitly choose those
imports, but they are not compatibility promises. For example:

```python
from hmcpctl.operations.inventory.capacity import fetch_capacity_report

report = await fetch_capacity_report(hmc)
```

The consumer-facing domain leaves declare their exports in `__all__`. A star import
selects those names. Existing explicit imports continue to resolve.

Use `hmcpctl.api` for the supported reads and mutations listed above. The original connection
boundary is documented in [ADR 0118](adr/0118-core-library-facade.md).
