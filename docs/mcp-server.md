# MCP server guide

[Documentation index](index.md) · [MCP quick start](../README.md#mcp-quick-start)

## MCP server

**`--access-policy NAME` is required.** The server refuses to start without one
rather than serving unbounded. If you are upgrading, generate a policy matching what
your server exposed before, read it, then select it — see
[Migrating to a required access policy](#migrating-to-a-required-access-policy).

Create a `lab` policy using the read-only example below before running these commands.
For first-time setup, the [MCP quick start](../README.md#mcp-quick-start) walks through
creating a policy and connecting a client.

```bash
hmcpctl serve --access-policy lab            # stdio — what MCP clients/agents expect
hmcpctl serve --access-policy lab --http --listen-host 127.0.0.1 --port 8000
# Explicitly enable the arbitrary-command MCP escape hatch when required. The policy
# must also grant hmc_run_command by name; the flag alone is not enough:
hmcpctl serve --access-policy lab --enable-arbitrary-command
hmcpctl serve --access-policy lab --audit-level WARNING   # authorization denials only on stderr
```

`--access-policy NAME` enforces the named policy from the platform-native
`access-policy.toml`: the server registers only the tools that policy permits, so
a withheld tool is absent from `tools/list` and from `hmc_search_tools`, and cannot be
called by name or through `hmc_invoke_tool`. Omitting
it is a usage error (exit 2) that starts nothing; a policy that is selected but
cannot be read, parsed, or compiled — or whose file does not exist — exits 1 and
starts nothing. Both refusals name the generator and the file they looked for.

All three dimensions — tools, connections, and targets — are enforced, and a
call is permitted only when a **single** grant covers all three together. A
grant that names your connection and a *different* grant that names your target
do not combine. Every refusal happens before the server opens any connection to
an HMC. Call `hmc_effective_permissions` on a running server to see what the
selected policy actually applies.

Connection scope is decided on the connection the call will *actually* select,
not on the `profile` string the caller passes, so a nickname is resolved to the
profile it targets before the check. Three consequences are worth knowing
before you author a policy:

- **`connections` entries must be profile keys**, not nicknames. A nickname is
  resolved away before the comparison, so granting one never matches.
- **When `HMC_HOST` is set, the server can reach exactly one HMC and the
  `profile` argument is ignored** — that is how `build_config` has always
  resolved. Every call is therefore evaluated as `<default>`, so grant
  `connections = ["<default>"]`; a policy naming profile keys denies everything
  in that deployment, and says so in the denial.
- **`<default>` binds late, and it binds to whatever the deployment resolves.**
  It is not a fixed HMC: absent `HMC_HOST` it follows `HMC_PROFILE`, then
  `default_profile` — which may itself be a nickname, so the granted connection
  can be two hops from anything written in the policy. Granting `<default>`
  beside a narrow profile list therefore also grants the current default, even
  when that is a profile the policy deliberately withholds. Do not grant it
  unless the deployment's default is a connection you mean to allow.

Omitting `profile` means `<default>`, which is *not* covered by a grant naming
the profile that happens to be the deployment default — grant both if callers
may omit the argument.

### What the policy does not bound

The access policy bounds **this MCP server**. It does not bound `hmcpctl`
commands run at a shell, and it does not bound a Python program importing the
supported reusable API — both reach the HMC directly under the operator's own
credentials. The [Python API guide](python-api.md) lists the supported connection,
inventory and job exports. MCP tools, CLI commands,
server composition modules, and operation modules remain explicit pre-release
module paths outside that compatibility contract. If you need a constraint that
binds a human at a shell, use HMC-side user roles.

Every MCP tool is dispatch-wrapped.
For a connectionless tool, the connection dimension is vacuous because the call
selects no profile to authorize. A grant must still reach the tool by tool or
effect class, and target authorization still applies. `hmc_list_configured_hosts`
returns every configured profile's name, host, user, and default flag, while
`hmc_effective_permissions` returns the policy's own grants. Both are
non-exhaustive connectionless tools, so a targets table cannot authorize either
one; they require `targets = "all-targets"`. A `connections = ["lab"]` read grant
with `all-targets` can therefore still disclose the `prod` inventory. When the
configuration or policy is sensitive, withhold these tools by name: enumerate
the permitted `tools` without granting the `read` effect class.

### Logical LPAR workflow

`tools/list` shows the [core tools](tools/index.md#listed-by-default) the active policy
permits ([ADR 0454](adr/0454-consumer-driven-release-verification.md),
[ADR 0330](adr/0330-default-listing-is-the-primary-catalog.md)). The logical workflow
below uses both listed tools and unlisted ones. Call inventory, planning, reconfiguration,
operation status and the two gateways by name when permitted.

| Step | Tool | Effect |
|------|------|--------|
| See what exists | `hmc_inventory` | `read` |
| Plan a new partition | `hmc_plan_lpar` | `read` |
| Create it, with storage, network and optional installer boot | `hmc_provision_lpar` | `destructive` |
| Change processors, memory, name, boot, disks or network adapters | `hmc_reconfigure_lpar` | `destructive` |
| Start, stop or restart it | `hmc_power_lpar` | `destructive` |
| Read its state, RMC, reference codes and resources | `hmc_inspect_lpar` | `read` |
| Hand it to an external consumer under a hold | `hmc_prepare_host_handoff` | `mutate` |
| Remove it | `hmc_decommission_lpar` | `destructive` |
| Follow a durable operation | `hmc_operation_status` | `read` |
| Find tools and invoke eligible targets | `hmc_search_tools`, `hmc_invoke_tool` | `read`, `destructive` |

Provision, reconfigure, power and decommission are durable operations keyed by the caller's
`request_id`. After authorization and admission, each call waits up to `wait_seconds` for its worker.
Work can continue after the call returns. Repeating the request returns the same operation, and
`continuation` resumes or abandons a paused one
([Logical operation state](#logical-operation-state)). Each logical tool runs its steps as the
specialist tools it names, so the policy must permit those too. The sections below and
[External-management holds](#external-management-holds) describe each tool; the
[MCP tool reference](tools/index.md) has every parameter.
The [0.3.0 core contract](compatibility.md#the-030-core-contract)
includes provision, power, inspect, host handoff and decommission. Clients that relied
on [0.2.0 discovery](compatibility.md#what-020-claims) need a way to call unlisted tools
by name, including the gateways.

### Tool search and invocation

`hmc_search_tools` (`read`) and `hmc_invoke_tool` (`destructive`) let a client find and call
tools by name without loading the whole catalog (ADR 0189). Both read this server's own
registry, so they see every tool the policy's ceiling admits and the capabilities this server
enabled, including the specialists `tools/list` does not carry. Search takes a `query` of at
most 200 characters or an exact `name`, returns at most 20 entries, and returns an input schema
only for an exact `name`.

`hmc_invoke_tool` runs the named tool's own registration, so that tool's argument validation,
connection and target scope, ownership guards and authorization audit record apply exactly as
for a direct call, and the audit stream carries a record for each of the two tools. Its result
is `{name, result}`, where `result` is what a direct call returns. It refuses the two gateway
tools, any `arbitrary-command` tool, and arguments over 64 KiB of JSON. An unknown name and one
the policy withholds or the server disabled get the same refusal.

Both tools are connectionless and declare no target, so like the tools above they need
`targets = "all-targets"`. Granting `hmc_invoke_tool` confers nothing by itself: each call
still needs a grant for the invoked tool. Because its effect is `destructive`, a grant of
`effects = ["read"]` does not reach it; name it in a grant's `tools` to allow it there.
A client that remembers approvals by tool name applies an approval of `hmc_invoke_tool` to
every tool invoke can reach, so a deployment that relies on per-tool client approval as its
human check should leave `hmc_invoke_tool` out of the policy.

### Arbitrary HMC commands

`hmc_run_command` is deliberately callable only by a direct MCP `tools/call` of its
name ([ADR 0391](adr/0391-arbitrary-command-direct-name-access.md)). It stays outside
the core `tools/list` catalog, even when enabled, and `hmc_invoke_tool` refuses
it. A client restricted to listed tools and gateway invocation cannot use this escape
hatch; it needs to support calling a known tool name directly. Prefer a dedicated tool
when one exists.

Start the server with `--enable-arbitrary-command`. The selected policy must explicitly
name `hmc_run_command` in a grant's `tools`; an `effects` grant does not enable it.
That same grant must cover the selected connection and use `targets = "all-targets"`.
The flag and these policy requirements are conjunctive; a direct call retains the
existing authorization checks and audit record.

For example, send this request through an initialized MCP session:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "hmc_run_command",
    "arguments": {"cmd": "lshmc -V"}
  }
}
```

`cmd` is the complete HMC CLI command. Optional `profile` selects a configured HMC
profile; omitting it uses `<default>`, following the deployment's environment/profile
settings described [above](#mcp-server). The example therefore needs a grant for
`connections = ["<default>"]`. With `HMC_HOST` set, `profile` is ignored and the
connection is `<default>` even if the request supplies it.

When `hmc_search_tools` is also granted, it can find this enabled, permitted tool and
return its input schema for `name: "hmc_run_command"`. Finding it does not permit
gateway invocation: call `hmc_run_command` directly. The
[command reference](tools/command.md) records its effect and registration requirements.

### Logical inventory

`hmc_inventory` (`read`) lists one connection's managed systems and partitions on one page,
with capacity, state and the hmcpctl owner (ADR 0196). Ids are `<connection>/<system uuid>`
and `<connection>/<system uuid>/<partition uuid>`, so equal names on different systems or
connections stay distinct. A page holds at most 16 systems and `limit` (1–200) partitions;
follow `next_cursor` for the rest.

Each part is authorized as the tool it delegates to, and the audit stream records each of
those decisions under that tool's name:

- enumerating systems needs `hmc_list_systems`; without it nothing is read, and the caller
  passes `systems` (1–16 names or UUIDs), each authorized as `hmc_list_lpars`;
- partitions need `hmc_list_lpars`, and owners `hmc_list_lpar_ownership`, for each system;
- capacity needs `hmc_capacity_report`, which only `targets = "all-targets"` grants.

A part that is denied or that the HMC fails to return is reported in that system's `sources`
as `denied` or `unavailable` and contributes no data; a missing figure is `null`, never zero.
`hmc_inventory` itself declares no target, so its own grant needs `targets = "all-targets"`;
the delegated tools' grants carry the target bound.

`hmc_plan_lpar` (`read`) plans provisioning one LPAR without writing or reserving anything
(ADR 0198). It takes provisioning's inputs, with `system_name_or_uuid` or `placement`, and an
optional `install`. It returns the selected system, VIOS and volume group, a `plan_digest`,
each evaluated candidate's blockers, the changes provisioning would make, and what it could not
verify. Placement evaluates at most 16 systems and selects the tightest fit with no blocker; two
qualifying VIOS and volume-group pairs are an `ambiguous` blocker, never a first match.
Pass the digest to `hmc_provision_lpar` as `expected_plan_digest`, and a new provision is
refused with `plan_digest_mismatch` unless a fresh plan of the same request still matches it;
that re-plan needs the same tools as planning.

Planning needs every tool it reads, all or nothing: `hmc_list_lpars`, `hmc_capacity_report`,
`hmc_list_virtual_networks`, `hmc_list_vios` and `hmc_list_volume_groups`, plus
`hmc_list_systems` when `placement` enumerates and `hmc_get_vios_storage_detail` for existing
storage. A withheld one refuses the call, naming it. Each read is then authorized as its tool
for its system (the caller's spelling, or the UUID when enumerated) or VIOS (its UUID), and a
denied target becomes a `denied` blocker that is not read. Under a targets table, grant
`hmc_capacity_report` separately at `targets = "all-targets"` and list VIOSes by UUID. Each
decision writes its own audit record, so one placement call can write a few hundred.

`hmc_power_lpar` (`destructive`) starts, stops or restarts one LPAR as a durable operation
(ADR 0190, ADR 0199). It needs `request_id`, `lpar_name_or_uuid`, `system_name_or_uuid` and
`action` (`start`, `stop` or `restart`); `mode` is `graceful` (PowerOff `osshutdown`, RMC must
be active except on IBM i, OS400) unless `immediate` is stated, and nothing switches to `immediate` on its own. The
call returns within `wait_seconds` with the operation record; the work continues, and
`hmc_operation_status` or a `continuation=resume` call reads it. A partition already in the
requested state completes with `already_in_state` true and no job. The final `result` carries
`observed_state`, the host power state only. A job not done in 300 seconds, or a state that has
not settled 120 seconds later, pauses as `needs_attention`; `resume` re-checks without submitting
again. An interrupted restart, or a stop or start whose job may still be queued, always needs
attention, so one operation never writes a second power job. `start` needs
`hmc_power_on_lpar`, and `stop` and `restart` need `hmc_power_off_lpar`: the policy must permit
that tool and admit the partition for it, on every call including a continuation. Crash with
dump stays `hmc_dump_restart_lpar`.

`hmc_provision_lpar` with `continuation=resume` never repeats an uncertain create on its own
(ADR 0559). When the create's outcome is unknown and no partition of that name is listed, the
call changes nothing and returns `needs_attention`. Check on the HMC that the managed system has
no such partition and that no create is still running, then resume with
`confirm_partition_absent=true`. The call looks again and creates only when it finds none. The
confirmation counts for that call only, is not recorded, and is refused without
`continuation=resume`. If that create is refused or its answer is lost, the next resume needs a
new confirmation. A client that resumes unattended must not set it by itself.

`hmc_reconfigure_lpar` (`destructive`) changes one LPAR's processors, memory, partition name,
boot order, virtual disks or network adapters, or detaches its installer media, as a durable
operation (ADR 0314). It needs `request_id`, `lpar_name_or_uuid`, `system_name_or_uuid` and a
`patch` of `name`, `processors`, `memory_mib`, `boot`, `installer_media`, `disks` and
`networks`; omitted fields are not touched. A partition whose last-activated profile is not its
default profile is refused before any write. Every change is planned before anything is
written, and `result.changes` says where
each one lives: `live` (running, RMC active, inside the running minimum and maximum, and an
increase unless `allow_disruption` is true), `profile` (a not-activated partition: its default
profile and current configuration both hold it) or `pending_activation` (saved in the default
profile only; `result.activation` names the profile whose activation applies it). A value outside
the profile's minimum or maximum widens that bound and is always `pending_activation`. Nothing
reboots the partition or changes its processor mode. `processors`, `memory_mib`,
`installer_media`, `disks` or `networks` need `exclusive_writer_window=true` (ADR 0242). `name`
needs `hmc_modify_lpar` and `hmc_rename_lpar`; `memory_mib` needs `hmc_dlpar_mem`, and
`processors` `hmc_dlpar_proc`, each with `hmc_update_partition_profile`. An interrupted profile
write resumes by reading the profile back; an interrupted DLPAR write always needs attention.

`boot` and `installer_media` act on a partition `hmc_provision_lpar` created.
`boot: root_disk` sets its next boot to its root disk (`hmc_set_lpar_boot_order`).
`installer_media: detach` removes the installer media mapping and keeps the medium in its
repository. For a new detach or executable resume, authorization checks the target on the
HMC before the worker wait begins. One `hmc_unmount_optical_media` grant must cover the connection,
the original system and LPAR selector strings, and the VIOS UUID recorded by provision.
An all-targets grant on that connection also works. New operations record the physical
target and medium at admission. An executable resume compares the original binding with
the current ledger. If neither a historical record nor its ledger identifies the VIOS,
a matching all-targets unmount grant can still replay or abandon that same operation
without opening an HMC connection. [ADR 0392](adr/0392-authorize-detach-on-the-provisioned-vios.md)

`disks.add` creates and maps a new disk
that decommission's `delete_owned` later deletes, and `disks.detach` removes one disk's mapping,
never the disk. `networks.add` and `networks.remove` add a client network adapter on a VLAN or
remove the one carrying a MAC. Disk and network changes then save the current configuration
into the default profile so they survive an activation. The tool reference lists the tools
each needs and the states that refuse them.

`hmc_inspect_lpar` (`read`) reports one LPAR's state and the sections named in `include`:
`rmc`, `refcodes` (at most 20, newest first, over SSH), `resources` (memory and processor
figures, plus the storage mappings each of the system's VIOSes holds for the partition, at most
16 VIOSes) and `profile_drift` (always `unavailable`: inspection does not compare profiles). It
needs `lpar_name_or_uuid` and `system_name_or_uuid`; `include` defaults to `rmc` and
`refcodes`. The partition is read as `hmc_get_lpar`, and a policy that withholds it refuses the
call. Each section is then authorized as the tool it uses (`hmc_read_lpar_refcodes`;
`hmc_list_vios` for the system and `hmc_get_vios_storage_detail` for each VIOS by UUID) and
reports `ok`, `unavailable` or `denied` on its own, with no data unless `ok` (ADR 0200).
`next_actions` names tools the capability ceiling admits, chosen from the state and RMC; a
target grant may still deny one. It never opens a console: `hmc_capture_lpar_console` is
named, not run.

The default `tools/list` contains permitted tools for the 45 core operations (ADRs 0330
and 0454). Each carries `primary` under `io.github.randomparity.hmcpctl/catalog-tier`.
Clients that can only call listed tools cannot use the gateways. Other clients can
call permitted tools by name and use [search and invocation](#tool-search-and-invocation)
under the same validation and authorization. There is no server flag to list every tool.

Three consequences follow from what a policy grants:

- `hmc_invoke_tool` is `destructive`, so an `effects = ["read"]` or read-and-mutate grant
  withholds it. The read-only example below lists permitted core reads. A client can call
  `hmc_search_tools` by name to find unlisted reads, then call them directly.
- Without either gateway, clients need to know the names of unlisted tools.
  A grant limited to non-core tools leaves `tools/list` empty.
- `hmc_run_command` is never listed and `hmc_invoke_tool` refuses it, so with
  `--enable-arbitrary-command` and a grant it is reachable only by a
  [direct call of its name](#arbitrary-hmc-commands).

A client receives no output schema for an unlisted tool, so it cannot validate a direct call's
structured result against one.

### Migrating to a required access policy

An access policy used to be optional; a server started without one exposed every tool on
every configured connection. It is now required, so an existing deployment that upgrades
without one stops serving. Two commands and a read:

```bash
# 1. Write it. This activates nothing, and prints the path it wrote to stdout.
hmcpctl config init-access-policy

# 2. Read it. It is one grant, and the tools array is the whole of your exposure.
$EDITOR ~/.config/hmcpctl/access-policy.toml   # macOS: ~/Library/Application Support/hmcpctl/

# 3. Select it, in whatever launches your server.
hmcpctl serve --access-policy legacy-equivalent
```

The generated `legacy-equivalent` policy grants exactly what the unpolicied server granted:
every ordinary tool, every configured connection plus `<default>`, and
`targets = "all-targets"`. **It is a migration aid, not a recommended posture.** A new
deployment should start from the read-only example below and add what it needs — the
generated policy is the widest one this system can express.

Six things are worth knowing before you run it.

- **`hmc_run_command` is not in it.** The escape hatch stays a separate decision:
  `--enable-arbitrary-command` alone never exposed it, and a generated grant that named it
  would undo that. If you ran with the flag, add `hmc_run_command` to the grant's `tools`
  by hand — and note it will show as a deletion in every future regeneration diff, because
  the generator cannot emit it.
- **Run it as the identity, and with the environment, that `serve` runs under.** Both
  resolve `access-policy.toml` through the same config directory, and the connection list
  is read from that identity's `config.toml`. Generating as your login user and serving as
  a systemd `User=` or a container uid writes a policy the server never reads, naming
  profiles it does not have.
- **A container or unit needs a resolvable `HOME` or `XDG_CONFIG_HOME`.** Under a uid with
  no passwd entry and neither variable set, the path cannot be resolved and the server
  cannot start at any setting.
- **It never overwrites.** To check a deployed policy after an upgrade, run:

  ```bash
  hmcpctl config diff-access-policy ~/.config/hmcpctl/access-policy.toml
  ```

  This renders what the current build plus your current `config.toml` would generate
  and prints a unified diff against the deployed policy, exiting non-zero on any
  difference — see [Detecting access-policy drift](#detecting-access-policy-drift)
  below. Compare **both** the `tools` and the `connections` arrays in that diff. The
  policy is a snapshot of each: a tool a later release adds, and a profile you add to
  `config.toml`, are both ungranted until you add them to the deployed file by hand.
  Nothing in a running server surfaces either gap — `hmc_effective_permissions`
  reports what was registered, which is exactly what the policy produced — so this
  diff is the detection path.
- **If `serve` reports an `unknown tool`, the policy is stale, not corrupt.** Preserve the
  reviewed deployed policy, then run `config diff-access-policy` against it. Alternatively,
  run `config init-access-policy --output /tmp/access-policy.new`, review the generated
  policy's legacy-equivalent breadth, diff it against the deployed policy, and merge the
  intended changes by hand. A file that cannot be read or parsed as TOML may genuinely be
  truncated or corrupt; preserve it for review and recovery before generating a scratch copy
  and manually restoring the reviewed policy decisions.
- **`config.toml` and `access-policy.toml` are different files with different jobs.**
  `config.toml` holds **HMC connection profiles** — which consoles you can reach, and how.
  `access-policy.toml` holds **server access policies** — what an MCP server may do with
  them. They have separate lifecycles, and a grant's `connections` entries are profile
  *keys* from `config.toml`, never profile contents.

### Detecting access-policy drift

A generated policy is a snapshot of two things that both move on: the tool surface of
the build that ran the generator, and the profile keys in `config.toml`. After an
upgrade adds a tool, or you add `[profiles.newsite]` and restart, the deployed policy
grants neither — silently, because `hmc_effective_permissions` reports only the
registered set, which is exactly what the policy produced.

`config diff-access-policy` makes the comparison routine instead of something an
operator has to remember to do:

```bash
hmcpctl config diff-access-policy ~/.config/hmcpctl/access-policy.toml
```

It renders the legacy-equivalent policy exactly as `config init-access-policy` would —
same generator, same config-directory resolution, so run it as the identity and with
the environment `serve` runs under — and prints a unified diff against the deployed
document. Exit codes: `0` identical, `1` different (the diff goes to stdout, so a CI
log captures it directly), `2` usage error, `3` the deployed file could not be read,
`4` generation failed. A CI gate or health check asserts on exit status `1`.

The command compares full documents, so a deliberately narrow authored policy always
differs from the generated one — point it at deployments running the generated
`legacy-equivalent` policy, or at a copy of it.

Policies live in `access-policy.toml`, beside `config.toml` in the same
platform-native directory. A minimal read-only policy:

```toml
[[policies.lab.grants]]
effects = ["read"]           # "read", "mutate", "destructive"
connections = ["<default>"]  # profile names, or "<default>" for the env HMC
targets = "all-targets"      # or a table; see "Narrowing targets" below
```

Starting with this policy prints one startup warning line to stderr:

```text
warning: access policy 'lab' withholds hmc_invoke_tool, so permitted specialists require direct calls by name; use hmc_search_tools to find them.
```

A grant must name at least one tool through `effects`, `tools`, or both, and
must name at least one connection. `targets` is either the string
`"all-targets"` or a table of target kind to selector strings — a bare array is
rejected. `hmc_run_command` cannot be reached by effect class: name it in a
grant's `tools` to grant it, start the server with `--enable-arbitrary-command`
as well, and grant it under `"all-targets"`, since it declares no target
selector. All three are required, and they compose conjunctively.

A limited-mutation policy — read anywhere the deployment reaches, but change only the
lab, and never destroy anything:

```toml
[[policies.limited.grants]]
effects = ["read"]
connections = ["lab", "prod", "<default>"]
targets = "all-targets"

[[policies.limited.grants]]
effects = ["mutate"]         # "destructive" is deliberately absent
connections = ["lab"]
targets = "all-targets"
```

And the legacy-equivalent policy, which `hmcpctl config init-access-policy` writes in full
— every ordinary tool named explicitly, which is why it is generated rather than typed:

```toml
[[policies.legacy-equivalent.grants]]
tools = [
    "hmc_add_network_adapter",
    "hmc_add_vfc_adapter",
    # ... every ordinary tool is named. hmc_run_command is not among them.
]
connections = ["<default>", "lab", "prod"]   # every profile key in config.toml
targets = "all-targets"
```

It names tools rather than granting `effects` deliberately: an effect-class grant would
silently confer every tool a later release adds, which is the silent privilege retention
the generator exists to replace.

### Narrowing `targets`

Substituting a table for `"all-targets"` is a much stronger statement than it
looks, so a narrowed policy is normally **two** grants:

```toml
# Exactly one partition, on exactly one system.
[[policies.lab.grants]]
tools = ["hmc_delete_lpar", "hmc_power_off_lpar"]
connections = ["lab"]
targets = { managed_system = ["sys-R1"], lpar = ["scratch-01"] }

# Everything console-wide, which no table can express.
[[policies.lab.grants]]
effects = ["read"]
connections = ["lab"]
targets = "all-targets"
```

Four rules explain why:

- **Every selector a tool declares must be supplied and must match** — not only
  the required ones. `hmc_power_off_lpar` takes an optional
  `system_name_or_uuid`; omitting it means "whichever system has a partition by
  that name", which a `managed_system` allowlist did not grant, so the call is
  refused. Likewise `hmc_list_lpars` without a system means *every* system.
- **Matching is exact string equality.** No globs, no case folding, and no
  name-to-UUID resolution — resolving would mean asking the HMC inside the
  check that is supposed to run before any HMC request. A policy written in
  names does not cover a call written in UUIDs, or the reverse.
- **A table never grants a tool it cannot bound.** Some tools declare no target
  selector at all (`hmc_list_systems`, `hmc_run_command` — they act on the
  console, whose identity *is* the connection). Others act on something the
  selectors do not name:
  `hmc_provision_lpar`'s `assignments` name vNIC backing VIOSes, DRC indexes
  and SR-IOV ports no selector declares, the
  LPAR-profile backup and restore pair write an arbitrary path on the HMC's own
  filesystem, two adapter tools take a VIOS *partition ID* (a slot number
  reused on every system in the fleet), and the two job tools accept a
  `job_href` whose path replaces the job UUID outright. Each of those needs a
  grant whose targets are `"all-targets"`. So do `hmc_effective_permissions` and
  `hmc_list_configured_hosts`, which read local state rather than an HMC and so
  have nothing a table could bind either. `hmc_effective_permissions` reports
  `exhaustive_targets: false` for every one of them. Naming any such tool in a
  grant's `tools` beside a table is refused at startup, with no exceptions.

  **A table-only policy therefore denies `hmc_effective_permissions` itself**, so
  a client has no way to ask the server what it may do. Give it the second grant
  above — that is what the `effects = ["read"]` / `"all-targets"` grant in the
  example is for — or expect the startup warning naming it.
- **An LPAR name is unique within a system, not across the fleet.** Every tool
  that takes an `lpar_name_or_uuid` also takes an optional
  `system_name_or_uuid`, and every LPM tool names its source system the same
  way ([ADR 0063](adr/0063-source-system-selectors-for-fleet-ambiguous-lpar-tools.md)),
  so the rule above pins the system on all of them: under a table, a call that
  omits the selector is refused, and one allowlist entry must match both
  migration endpoints. Where you grant a tool under `"all-targets"`, or call it
  outside a table-constrained policy and omit the selector, a partition name is
  still matched on whichever system has one — list partition **UUIDs** there,
  which are unique across the fleet.

**Granting power-off without the crash.** `hmc_power_off_lpar` cannot crash a partition;
the PowerOff `dumprestart` crash and platform dump is its own tool, `hmc_dump_restart_lpar`
([ADR 0188](adr/0188-dump-restart-is-its-own-operation.md)). A grant that names only
`hmc_power_off_lpar`, like the example above, withholds the crash. Name
`hmc_dump_restart_lpar` beside it to allow the crash. `effects = ["destructive"]` admits
both, which is one more reason to name tools.

### Startup warnings

`serve` writes these to stderr, never stdout, which carries JSON-RPC on stdio — with
one caveat that applies to the audit records below as well: a launcher merging the
descriptors (`serve 2>&1`, or a unit file doing the same) makes stderr *become* the
JSON-RPC channel, and nothing inside the process can detect that.

| Condition | What it means |
|-----------|---------------|
| The served surface has no tools | The policy withholds everything reachable; nothing the server is asked to do will succeed. Suppresses the permissions and gateway warning lines below. |
| The policy withholds `hmc_effective_permissions` | The server cannot report its own permissions to a client. Any policy that neither grants the `read` effect class nor names the tool in a grant's `tools` causes this. |
| The policy withholds `hmc_invoke_tool` | Permitted specialists require direct calls by name. If `hmc_search_tools` is also withheld, the same warning names both gateways and explains that clients must already know permitted specialist names. |
| `--enable-arbitrary-command` was passed but the policy does not grant `hmc_run_command` | The flag and the ceiling compose conjunctively, so the escape hatch is not exposed. Name it in a grant's `tools` to allow it. |
| A grant's `targets` table cannot bind some of the tools it reaches | One line per such grant, naming them. Those tools are registered and advertised, and every call to them is denied — a table cannot bound them, so only an `"all-targets"` grant reaches them. Watch for `hmc_effective_permissions` in the list: when it is there, the server cannot report its own permissions even though the policy grants the tool. |

> **Security:** the streamable-HTTP transport is **unauthenticated**. It
> exposes enabled tools — including user administration — to anyone who can reach the
> port. Keep the default loopback bind. `serve --http` refuses a
> non-loopback `--listen-host` unless `--allow-remote` is passed; if you need remote
> access, put an authenticated reverse proxy (MCP gateway or HTTPS proxy with
> bearer-token auth) in front and never expose the port directly. The arbitrary
> `hmc_run_command` escape hatch is disabled unless the server starts with
> `--enable-arbitrary-command`.

An authorized `hmc_run_command` call can collect up to 1 MiB of stdout and
stderr combined. If the response exceeds that limit, the tool aborts the SSH
connection and returns an error. Check the outcome before retrying a command
that changes state. A channel closed without an exit status also leaves the
outcome unknown, even for a small response. For read-only inventory, narrow
the query to reduce output.

Every tool is documented in the
[MCP tool reference](tools/index.md):
one page per operation domain, each row carrying the tool's effect class, operation, target
kind, and summary. Those pages are generated from the server's own registry by
`scripts/gen_tool_reference.py`, and `just tool-docs-check` fails CI when they fall behind the
code — which the hand-maintained table this replaced had no way to do. MCP clients also receive
a rendered description for every tool parameter, including fields nested inside structured
inputs such as LPAR resources, firmware update parameters, and VIOS update repositories.

`hmc_effective_permissions` discloses the selected policy's name, its absolute
path, every connection token, and every target selector to any MCP client that
can call it. Since #470 it also discloses, per granted connection, the effective
`authorize_power_operations` value; whether `HMC_AUTHORIZE_POWER_OPERATIONS` is
exported in the served process's environment and whether that spelling is exact
or a case variant; whether each granted connection resolves in `config.toml`, as
`source: unresolved`; and, inferably, whether `HMC_HOST` is set, because the guard
rows then collapse to `<default>` while `declared_grants` still names the profiles.
It carries no credential. One caveat since the generator exists: a generated
`legacy-equivalent` policy has `config.toml`'s profile **keys** as its
`connections`, so those names reach the client through this tool — names only, and
strictly less than `hmc_list_configured_hosts` discloses to the same caller. If your
profile keys are themselves sensitive, withhold both tools by name. The policy
path is the exception it is not — it is built from `XDG_CONFIG_HOME` (Linux),
`%APPDATA%` (Windows), or your home directory, so it names the account, and it
is disclosed deliberately so an operator can tell which file is in effect. Any
policy that neither grants the `read` effect class nor names the tool in a
grant's `tools` withholds it; a policy granting `read` reaches it and cannot
exclude it.

`hmc_fleet_health` and `systems health` return only exceptions across the whole
estate: non-operating systems, non-running VIOS partitions, LPARs with inactive
RMC. This is not equivalent to composing N
`hmc_system_summary` calls or using `hmc_capacity_report`, which report per-system
inventory and capacity rather than individual unhealthy resources. Job health is not
part of it: no captured HMC serves the global Job feed it would need (#1202).

### Authorization audit records

With a policy selected, every authorization decision writes one line of JSON to stderr
on the `hmcpctl.audit` logger — policy, tool, effect class, decision, a stable reason
code, the connection selector, and the declared target selectors. Denials are `WARNING`
and permits are `INFO`. Credentials, whole argument sets, command text, and response
bodies are absent by construction.

`--audit-level LEVEL` on `hmcpctl serve` tunes that stream: `DEBUG` and `INFO` keep both
records (the default), `WARNING` keeps denials only, and `ERROR` or `CRITICAL` silences it.
An unknown level name is a usage error that starts nothing.

Every deployment writes these, because every deployment now selects a policy. Delivery is
**asynchronous and droppable**: records go onto a bounded in-memory queue drained by one
background thread, so a destination nobody is reading can cost you records but cannot stop
the server answering. A dropped line is never silent — the next line that lands is preceded
by `{"event": "records-dropped", "count": N}`. See
[ADR 0043](adr/0043-non-blocking-stderr-diagnostics.md); a full trail still wants
something reading the server's stderr (under stdio that is the MCP client, not you; under
`--http` it is whatever supervisor or journal collects the unit's stderr). ADR 0011
ownership-override and ownership-denied records are not policy-gated and are emitted on
the CLI and Python API paths too.

See [docs/authorization-audit.md](authorization-audit.md) for the field set, the
reason codes, and how to route or silence them.

### Logical operation state

The logical LPAR tools record their progress in a local SQLite store, `operations.sqlite3`,
beside `store-id` and `execution.lock` in one state directory: `HMCPCTL_STATE_DIR` when set,
otherwise the platform state directory. `hmc_power_lpar`, `hmc_reconfigure_lpar`,
`hmc_provision_lpar`, `hmc_decommission_lpar` and their CLI mirrors `hmcpctl lpars provision`
and `hmcpctl lpars decommission` start logical operations, so the store is created by the first
of them to run (a provision or decommission `dry_run` records nothing).
`hmcpctl operations list` and `hmcpctl operations abandon` read and abandon any agent's records
([local logical-operation records](hmc-cli-cheatsheet.md#local-logical-operation-records)). The
directory is created with mode `0700` and its files with `0600`; hmcpctl refuses a directory or
file that other users can access.

One process at a time runs logical operations. Another session can read status but refuses
a mutation, naming the pid of the process that holds the lock. When a process exits mid-operation,
status keeps showing `running` until a process that can take the lock recovers it. Nothing resumes
on its own: a logical tool continues an operation only on a call with `continuation: resume`.

Terminal operations are pruned 30 days after they end, and each operation keeps its newest 1,024
events. Pruning never touches the resource ledger. `hmc_decommission_lpar` with
`storage_cleanup=delete_owned` removes the entry of each disk or medium it deletes (ADR 0323);
nothing removes the entries of retained storage or of the partition itself. A new operation is refused with `store_full` once non-terminal
operations plus ledger entries reach 10,000. To back up or delete the store, stop every hmcpctl
process first and handle the whole directory; deleting `operations.sqlite3` alone is refused as
a lost store. A restored backup lacks everything recorded after it was taken: HMC writes made
since, whole operations started since, and their ledger entries and partition guards. Resuming
an operation from it would repeat those writes, and retrying a `request_id` started after it
would run that operation again. Unless no logical operation ran after the backup, inventory the
HMC for resources created since, abandon each non-terminal operation in the restored store
instead of resuming it, and have agents use new `request_id` values. Never remove
`execution.lock` while any hmcpctl process runs: another process could
then take the lock and resume an operation the first is still running.

The store keeps the request arguments, and `hmc_operation_status` never returns them. The tool
reads only the local store and makes no HMC call. It lists the calling agent's operations newest
first, with their effects, newest 200 events, warnings and the continuations their state accepts,
and pages with `next_cursor`. `profile` selects whose records it lists: those with that profile's
`agent_id` (`hmcpctl` when unset) that were started on that profile's connection and HMC host,
or on the environment connection and its `HMC_HOST` when `profile` is omitted.

### External-management holds

A hold marks a partition as handed to an external consumer such as kdive (ADR 0193). The store
keeps at most one hold per partition. While a partition is held, this host's MCP server and CLI
refuse every partition-mutation tool and command that resolves it, with `partition_held`, unless
the call presents the hold's `hold_id`. Every such tool takes an optional `hold_id` argument and
every such CLI command takes `--hold-id`; `hold_id` is not part of a logical operation's
request, so a continuation of a paused operation may add it. A logical operation refused for a
hold ends `failed`, and a repeat of its `request_id` returns that record, so retry with a new
`request_id`. Reads, `hmc_capture_lpar_console` and the handoff tool
are not refused. A store that cannot be read refuses these calls too.

System-wide partition writes also consult the hold store (ADR 0343): `hmc_modify_system`,
`hmc_power_on_system`, `hmc_power_off_system`, `hmc_activate_system_profile`,
`hmc_restore_lpar_profiles` and `hmc_update_firmware` refuse with `system_held` when any
partition on the selected system is held. Their existing CLI mirrors enforce the same rule.
Release all holds on that system first; neither a matching `hold_id` nor ownership override
bypasses it. The entire tool is covered, including rename-only modification and validate-only
profile activation. This is a check at system resolution, not a lock spanning an HMC job:
coordinate handoff with operations already admitted before the hold was placed.

A hold binds only this host's front ends. The library API, other hosts, the HMC GUI, direct
HMC commands, `hmc_run_command` and `hmcpctl raw` remain unfenced. Other unchecked tools are
listed in the handoff document. While any hold exists, a mutation that names its partition
only by name over SSH resolves the name through REST first; when REST cannot identify it,
the call is refused with `partition_hold_unverified`.

`hmc_prepare_host_handoff` places and releases holds (ADR 0329). `prepare` with `hold` true and a
`consumer_label` places the partition's hold and returns its `hold_id` only to the placing agent
id; a repeat from that agent with the same label returns the same hold, which is how to recover a
lost response. It is refused while a logical operation runs on the partition or another agent or
label holds it. `prepare` also returns a handoff document: `observed` facts read during the call,
`declared` facts from this host's provision record (what was requested, with that operation's
state and outcome), the guest facts left `unverified` for kdive, and `unfenced` and
`unchecked_tools`, which say what a hold does not stop. It needs `hmc_get_lpar`,
`hmc_list_lpar_ownership` and `hmc_get_vios_storage_detail`; the storage section is read as
`hmc_list_vios` and each VIOS's detail, and the adapters section as `hmc_list_adapters`, each
reported `denied` when the policy withholds it. `release` drops the hold given its `hold_id` or
from the placing agent. Neither action writes to the HMC.

Holds never expire. `hmcpctl holds list` shows every hold on the host, without its `hold_id`,
and `hmcpctl holds release <partition-uuid>` releases one; neither contacts the HMC, and release
never deletes the partition. A restored backup lacks holds placed after it was taken, and
deleting the state directory removes every hold: list the holds first and have them placed again.

Holds arrived with store schema 2. The first hmcpctl process of this version to open an older
store adds the holds table in place, keeping every operation, guard and ledger entry. The change
is one-way: restart every hmcpctl process after upgrading. An older process that then reports
the store as corrupt with `unknown schema version` needs a restart or an upgrade, not a
deleted store.

### Authorizing an LPAR network boot

For a network boot, explicitly name the power tool and enable the operation in the same
matching grant in `access-policy.toml`.

```toml
[[policies.install.grants]]
tools = ["hmc_power_on_lpar"]
allow_netboot = true
connections = ["lab"]
targets = { managed_system = ["example-system"], lpar = ["example-client"] }
```

Set `netboot_server_allowlist = "192.0.2.10"` in the `lab` connection profile.
Use individual profile values when connections require different boot servers.
Exporting `HMC_NETBOOT_SERVER_ALLOWLIST` overrides every profile in the process.
An empty list denies network boot. Ordinary PowerOn
continues to use its existing grants. For this grant, pass `profile="lab"`,
`system_name_or_uuid="example-system"` and `lpar_name_or_uuid="example-client"`.
The target must be an inactive AIX/Linux partition. Supply its contained partition
profile UUID, `operation_type="netboot"` and a `netboot` object with
`adapter_mac`, `ip_address`, `server_ip_address`, `gateway` and `subnet_mask`.
The tool looks up the adapter on that profile before submitting PowerOn.

## Client setup

The [README quick start](../README.md#mcp-quick-start) shows a stdio client configuration.
The client must launch the installed `hmcpctl` executable with the connection environment
and access-policy file available to that process.

### Use with Hermes Agent

```bash
hermes mcp add hmc -- hmcpctl serve \
  --access-policy legacy-equivalent
```

See [Operation details](operations.md) for collection limits, selectors, units, and
firmware-specific behavior.
