# kdive Tier A contract

[Documentation index](index.md)

What kdive's BYO-host provider may rely on when it adopts a partition somebody else
provisioned: power, state and RMC readback, and a bounded read-only console capture. Every
name on this page is checked against the installed package by
[its structural test](../tests/app/test_kdive_tier_a_contract.py).

## Import path and status

kdive imports the LPAR domain modules under `hmcpctl.operations.lpar`:

| Need | Import |
|------|--------|
| Power on, off, cycle, reset | `hmcpctl.operations.lpar.activation.submit_power_on_lpar` and `hmcpctl.operations.lpar.activation.power_off_lpar`, returning `hmcpctl.operations.lpar.activation.LparPowerResult` |
| Partition and RMC readback | `hmcpctl.operations.lpar.inventory.get_lpar` |
| Partition state only | `hmcpctl.operations.lpar.inventory.get_lpar_state` |
| Console capture | `hmcpctl.operations.lpar.console.capture_lpar_console_by_selector` |
| Ownership readback | `hmcpctl.operations.lpar.ownership.list_lpar_ownership`, returning `hmcpctl.operations.systems.fleet.FleetListing`, whose `hmcpctl.operations.systems.fleet.FleetListing.entries` holds the rows |

These are **pre-release** domain operations: importable, but not compatibility promises.
The [0.3.0 core contract](compatibility.md#the-030-core-contract) covers typed partition,
state and ownership reads, power and passive console capture through
[`hmcpctl.api`](python-api.md).
For direct domain imports, pin a release tag or a commit and expect signatures to change.

Of these, 0.1.0 claimed live verification for power on, delayed and immediate power off,
partition and state readback, and console capture. 0.2.0 does not claim them again: its
claim covers the logical LPAR workflow, including `hmc_prepare_host_handoff` below
([what 0.2.0 claims](compatibility.md#what-020-claims)). Cycle, reset and graceful off,
the RMC fields of the partition readback, ownership readback and the force crash
(`hmc_dump_restart_lpar`) were outside both release claims.

The same operations are MCP tools: `hmc_power_on_lpar`, `hmc_power_off_lpar`,
`hmc_dump_restart_lpar`, `hmc_get_lpar`, `hmc_get_lpar_state`, `hmc_capture_lpar_console`, and
`hmc_list_lpar_ownership`.

## PowerAction in job terms

kdive's `PowerAction` maps onto the HMC's PowerOn and PowerOff jobs. The PowerOff values are
the job's own parameters ([ADR 0164](adr/0164-lpar-poweroff-operation-parameters.md); the
mapping comes from epic #871 and issue #872):

| `PowerAction` | Job | Operation and arguments |
|---------------|-----|------------------------|
| `on` | PowerOn | `submit_power_on_lpar` |
| `off` | PowerOff | `power_off_lpar`, `operation=shutdown`, `immediate=True` |
| `cycle` | PowerOff with restart | as `off`, plus `restart=True` |
| `reset` | PowerOff with restart | as `off`, plus `restart=True` |
| graceful off | PowerOff | `power_off_lpar`, `operation=osshutdown` |
| force crash | PowerOff | `power_off_lpar`, `operation=dumprestart`, `allow_dump_restart=True` |

- `cycle` and `reset` submit the same job; the HMC cannot tell them apart.
- `operation=osshutdown` asks the partition's operating system to shut down and needs an
  active RMC connection to it.
- `operation=dumprestart` crashes the partition and takes a platform dump. It is refused with
  a `ValueError` unless `allow_dump_restart=True`; nothing else asks for confirmation.
- Over MCP the force crash is `hmc_dump_restart_lpar`, not `hmc_power_off_lpar`, so an access
  policy grants it separately ([ADR 0188](adr/0188-dump-restart-is-its-own-operation.md)).
- The vendor's fourth value, `dumpretry`, is not accepted.
- `on` submits a job only from the 'not activated' state, unless `force=True`. An activated
  partition ('running', 'starting', 'open firmware') submits no job and reports
  `already_activated`; any other state is refused with an HTTP 409 error naming it.
  With `force=True` the job is always submitted; outside 'not activated' the HMC fails it
  (HSCL3681).
- With `wait=True`, a wait that times out returns the last-seen, non-terminal job. Poll it
  with `hmcpctl.operations.jobs.get_job` (tool: `hmc_get_job`); do not resubmit, least of
  all an `operation=dumprestart`.

## Console capture

`hmcpctl.operations.lpar.console.capture_lpar_console_by_selector` holds the partition's one
virtual terminal for a bounded window (duration, byte and idle limits) and returns the raw
bytes.

- **Read-only by construction.** The capture's stdin is a sealed pipe that is never written;
  no parameter or code path sends a byte to the console
  ([ADR 0072](adr/0072-bounded-lpar-console-capture.md)). A partition at an SMS menu or an
  installer prompt receives no input from a capture.
- **Released.** `hmcpctl.ssh.console.ConsoleCapture.released` is true only after an
  independent `mkvterm` probe proves the terminal slot free. False means the console may
  still be held and further console access should be treated as broken, except when
  `hmcpctl.ssh.console.ConsoleCapture.error` names
  `hmcpctl.ssh.console.ConsoleHoldLostError`: another client ended the hold, and hmcpctl
  issued no `rmvterm` against it.
- **Contention.** When another session already holds the terminal, the capture raises
  `hmcpctl.ssh.console.ConsoleHeldError`, captures nothing, and never takes the terminal
  over. It raises the same error after acquisition when the HMC's contention sentence
  appears in the captured output; its own hold has then been released, and the message
  says whether that release was proven. Neither path returns captured bytes.
- **Writing is a different class.** `hmcpctl.ssh.console.WritableConsoleSession`
  ([ADR 0176](adr/0176-console-input-and-exclusive-raw-mode.md)) is the only type that can
  write to a console. The capture never constructs it, and this contract does not cover it.
  The continuous read-only session is recorded in
  [ADR 0170](adr/0170-continuous-console-session.md) and is not part of Tier A.

## Ownership opt-in

`HMC_AUTHORIZE_POWER_OPERATIONS` (profile key `authorize_power_operations`) is off by
default. Off, the power operations read no ownership and open no SSH connection: they can power
a partition another agent owns. A provider that cares reads
`hmcpctl.operations.lpar.ownership.list_lpar_ownership` itself.

On, the power operations read the partition's ownership stamp and refuse a partition another agent
owns unless the caller passes `ownership_override=True`, which records an audited override.
When no managed-system selector is given they find the owning system, which is a
fleet-wide search; an override skips that search. A failed ownership read fails the call
with no job submitted. See
[ADR 0092](adr/0092-uniform-lpar-ownership-authorization-rule.md).

## Holds

A partition handed to kdive can carry an external-management hold
([ADR 0193](adr/0193-host-handoff-external-management-hold.md)). The agent that hands the
partition over calls `hmc_prepare_host_handoff` with `hold` true and a `consumer_label`; the
result's `hold` carries the `hold_id`, returned only to that agent, which passes it to kdive.
The tool's `document` reports what was observed during the call, what this host's provision
declared, and what kdive's doctor/adopt still has to check
([ADR 0329](adr/0329-host-handoff-document-sources.md)). It never claims the guest is ready.

- **MCP power calls on a held partition need `hold_id`.** `hmc_power_on_lpar`,
  `hmc_power_off_lpar`, `hmc_dump_restart_lpar` and `hmc_power_lpar` refuse a held partition
  with `partition_held` unless the call presents the matching `hold_id`, whatever
  `authorize_power_operations` is set to. Console capture (`hmc_capture_lpar_console`) and
  reads are not checked.
- **System-wide partition writes require release first.** System modification, power on/off,
  system-profile activation, profile restore and firmware update refuse `system_held` while
  any partition on that system is held ([ADR 0343](adr/0343-system-write-hold-fence.md)).
  These whole-tool checks have no token or ownership override, including validate-only
  activation and rename-only modification. Existing CLI mirrors enforce the same rule.
  Coordinate handoff with already-admitted system operations; this check does not lock a job.
- **Library calls are not checked.** The hold binds the MCP server and CLI on the host that
  placed it. The library operations above, hmcpctl on other hosts, the HMC GUI and direct
  HMC commands are not fenced, nor is any tool the hold hook does not check; the document's
  `unfenced` and `unchecked_tools` name them.
- **Release is explicit.** `hmc_prepare_host_handoff` with `action` release and the
  `hold_id` drops the hold and never deletes the partition. Holds do not expire; the host's
  operator can list and release them with `hmcpctl holds`.

## SSH host-key verification

Console capture and the power operations' guarded ownership check run over SSH;
`list_lpar_ownership` is a REST read. `HMC_SSH_VERIFY_HOST_KEY` (profile key
`ssh_verify_host_key`) defaults to true: the HMC's host key must already be in the process
user's `~/.ssh/known_hosts` ([SSH trust setup](HMC_HINTS.md#ssh-host-key-trust)). Setting it
false disables server authentication for sessions that carry the HMC credentials, and every
connection warns.
