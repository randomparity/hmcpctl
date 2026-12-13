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

`hmcpctl.api` supports six connection exports and 19 read operations, along with
their result types and exceptions. The connection exports are `HMCClient`, `HMCConfig`,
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

Use `hmcpctl.api` for the supported reads listed above. The original connection
boundary is documented in [ADR 0118](adr/0118-core-library-facade.md).
