# Running a live test against real HMC hardware

For release qualification, follow the exact-tag core policy in
[Releasing](development.md#core-release-sequence) and
[ADR 0454](adr/0454-consumer-driven-release-verification.md).
The release-window command produces external exact-candidate coverage under ADR 0454.
History appends and post-tag binding remain later reviewed offline work.
Named-arm details remain the reference for inspecting an authorized attempt and
its recovery. This documentation authorizes no live run.

A live run **creates, mutates and deletes real partitions and profiles on a
managed system**. Nothing here runs in CI, and no `just` recipe reaches an HMC:
every command below is one you run deliberately.

## Before you start

You need a host with network reach to the HMC, credentials for it, and this
repository checked out with `just setup` already run.

Credentials resolve in this order, highest first:

1. `HMC_*` environment variables already set
2. `config.toml` in the platform config directory — the documented profile
3. a local `.env` file

That directory is `~/.config/hmcpctl` on Linux (or `$XDG_CONFIG_HOME/hmcpctl`)
and `~/Library/Application Support/hmcpctl` on macOS. The runner resolves it
per platform; when it finds nothing it prints the path it looked in.

The shared preflight, runner startup and standalone recovery credential paths use the same settings loader. The packet-backed serial-adapter, boot-start, Ethernet-update, system-profile
source and activation-source, VIOS AME and boot-source, and vNIC creation-policy
procedures apply the TOML file and directory policy below before authentication.
Each uses its existing explicit or default profile, process exports and exported
named password. These procedures do not load a supplementary `.env`. The
system-profile activation check reads its raw and effective fields from one
admitted document. VIOS AME and boot-source packets attest the trusted loader
and file-permission code in their exact per-revision source lists; recovery uses
the packet's original tested commit and tree.
An explicitly selected profile must resolve. A profile’s `password_env` uses
the exact variable name, first from the environment and then from `.env`.
Use a dedicated name; scenario and observation settings cannot carry a password.
A matching pair of surrounding quotes in `.env` delimits the value. Quotes
inside the pair remain part of the password. The loader recognizes CR, LF and CRLF record endings
and preserves other Unicode whitespace within quotes.

Keep both files and their directory chains under the control of your account
or root. Use regular files of at most 1 MiB, with no final symlink or group or
other write access. The file’s immediate directory must belong to the operator or
root and exclude other writers. An earlier directory such as `/tmp` may be sticky.
Store files in your own subdirectory when using a shared temporary directory.

Profiles containing a literal password and supplementary files containing
`HMC_PASSWORD` or any profile’s named password must restrict access on the file
itself. Set credential-bearing files to mode `0600`, including files inside
a mode-`0700` directory. A nonsecret profile can use mode `0644`.

On macOS, use a local volume with ownership enabled. Inspect the file and its
directories with `ls -le`. Remove applicable ACL allow entries that permit other
accounts to read credentials or permit changes to inputs. The loader treats
allow entries conservatively, so remove redundant owner-only allow entries
with these rights as well. On Linux, the effective POSIX ACL mask contributes
to the mode bits. Use local ext2/3/4, XFS, Btrfs, F2FS or tmpfs with unmapped ownership
and readable procfs mount and identity records. The check covers `/` and each
ancestor of both files. An OverlayFS mount can hide the ownership of its backing
layers, so live configuration refuses an overlay-root container even when the
files are on a mounted volume. Run directly on a supported Linux host or VM
with a supported root filesystem, or on local macOS storage as described above.

The private ST42 volume-group producer requires a host, account and REST
password. Its served inventory uses that admitted configuration with the
registered command on SSH port 22. The private selector reads `~/.ssh/config`
and ignores `Host` blocks that cannot apply to the configured host, whatever
directives they hold. It evaluates `Host` patterns, wildcards and negation as
OpenSSH and AsyncSSH do, and refuses when they disagree, when matching depends
on letter case, or when a pattern holds quotes, comments or other characters
it cannot decide. Settings before the first `Host` line, in `Host *` and in
blocks that match the host may use only literal `HostName`, `Port` and
`HostKeyAlias`, plus `ServerAliveInterval`, `ServerAliveCountMax`,
`ConnectTimeout` and `TCPKeepAlive` in the forms
[ADR 0408](adr/0408-admit-keepalive-directives-in-direct-ssh-config.md)
lists; those four are ignored. The first applicable `HostName` must be the configured host
and the first applicable `Port` must be 22. `Match` and `Include` refuse in
every block, as does a carriage return that does not end a line. A refusal
names the line number and directive
([ADR 0400](adr/0400-scope-direct-ssh-config-admission-to-applicable-blocks.md)).
The `vg-lifecycle` preflight prints that reason and names the refusing source,
REST/native or direct SSH, before it exits 1. An explicit key must be
operator-private. Its adjacent `-cert.pub` or `.pub` companion, when present,
must be readable, nonempty, valid and match the key.
The private SSH connection requires a credential challenge, an account spelling
preserved by SSH and a currently valid user certificate when one is selected.
Enabled host verification requires a readable known-hosts file and binds the
active conventional X.509 sources. The native client binds session cleanup to
the origin that issued the token and retires that session before replacing it.

On Linux, the private ST42 native client resolves OpenSSL's system CA file
and directory before opening the connection and supplies those paths to TLS.
If it cannot identify a usable default file or hashed CA directory, set
`HMC_CA_BUNDLE` to the operator-approved PEM bundle.

A selected certificate supplies the certified identity. The bound connection
disables agent lookup and uses the admitted authentication method.

The native source witness records the authenticated account, negotiated HTTPS
port and nonsecret source digests. An implicit HTTPS port can fall back from
443 to 12443. An explicitly configured port must match. The private recovery
check compares the retained and current sources before logon, including for a
confirmed zero-write observation. These checks support the private producer;
the named lifecycle and terminal recovery integration are tracked separately.

A runner invocation that publishes settings from files or serves an ISO requires
exclusive use of the process environment. It removes file-derived settings on exit
and restores the original ISO allowlist, including the case of caller exports,
after success, failure or cancellation. Direct async calls with explicit connections
can run concurrently with each other when their selections do not serve an ISO.

Scenario settings — every `LIVE_TEST_*` key — come **only** from `.env`. That
file is git-ignored and must stay that way; it names the managed system a run
will create and delete partitions on.
`.env.example` lists every required key. Size the scratch partition's
processing units, `LIVE_TEST_SCRATCH_CREATE_DESIRED_PROCS` and
`LIVE_TEST_SCRATCH_CREATE_MAX_PROCS`, for its vCPU counts on your platform:
the create sends them explicitly, and the HMC refuses too few units per
virtual processor.

For media-serving selections, the runner’s in-process MCP application downloads
the ISO, then uploads the file to the HMC. Set both `LIVE_TEST_ISO_BIND_HOST`
and `LIVE_TEST_ISO_ADVERTISED_HOST` to `127.0.0.1` to keep the HTTP transfer
on the runner. To use another interface, bind to its specific local IPv4 address
or a hostname resolving to it, and advertise a host the downloader can reach.
Preflight and listener startup both refuse wildcard binds.

round2's provisioning subtasks (13 and 14) need two settings a fresh lab cannot
supply from its own partitions:

- `LIVE_TEST_PROVISION_VLAN_ID` — the VLAN for the provisioned partition's client
  adapter. It must already have a virtual network on `LIVE_TEST_SYSTEM_NAME`; the
  runner never creates one. Subtask 14 lists the virtual networks and stops before
  deleting anything when the VLAN is not there.
- `LIVE_TEST_PROVISION_DISK_MIB` — the size of subtask 14's temporary test disk,
  in MiB and a multiple of 1024.

ST14 fills missing baseline resource values from the provisioning settings.
It omits processing units, so use `LIVE_TEST_PROVISION_DESIRED_VCPUS=1` and
a maximum of at least two virtual CPUs. Update older examples that specify
three desired CPUs. ST14 checks the selected values before allocating the disk
and stops if the create validator rejects them.

ST14 checks partition names and IDs on the selected system before allocation,
at cleanup and after decommission. If the listing is unreadable, ambiguous or
missing the selected VIOS, ST14 stops. Check recovery before retrying, even
when the partition create failed. An empty tool reply cannot authorize deletion.

## 1. Ask whether the run would start

```sh
uv run --no-sync python scripts/live_test_preflight.py --group dedicated
```

`--no-sync` is required on every command in this document. A bare `uv run`
prunes the `app` extra and the runner stops importing.

Preflight runs the runner's configuration checks, then checks the inputs of
each selected runnable arm for fictional sample identifiers. Before any HMC
probe, it lists the groups and environment variables to replace in `.env` and
exits nonzero if any still match their template values. This also applies to
`--skip-hardware`. Disabled opt-in arms keep their SKIP verdict. Exit 0 means
the selection passed preflight.

It also prints what each arm will touch:

```
predicted arms — the run decides; a RUNNABLE arm may still SKIP
  dedicated  RUNNABLE configured
    will mutate: managed system sys-R1
    will mutate: partitions named live-pcie-* (created, then deleted)
    will mutate: profile default io_slots (assigned, then restored)
    will mutate: dedicated slot 21010020
    envelope:    admitted (ADR 0053 envelope)
```

**Read that list before continuing.** It is the last point at which nothing has
been changed.

Two things preflight reports but does not block on: an unreachable HMC, and a
managed system outside the ADR 0053 envelope. Both make the arm SKIP, which is
correct behaviour, not a failure. Add `--skip-hardware` to predict from
configuration alone and contact no HMC.

For round2 it also prints a `provision VLAN:` line. `no virtual network on VLAN
<id>` means subtasks 13 and 14 will fail: set `LIVE_TEST_PROVISION_VLAN_ID` to a
VLAN that has one before running. This line does not change the exit status
either.

With `LIVE_TEST_NETWORK_TARGET_JSON` set (see [the network arm](#the-network-arm)),
preflight also checks that target for each selection that runs subtask 2: `network`,
`network-core`, `round2`, `all` and the default of every arm. It reads the HMC, system, partition, switches,
trunk adapters and networks, changes nothing, and applies the check subtask 9 uses. Unlike the
two reports above, this one blocks. If the readings differ from the target, or one cannot be
read, it prints `preflight refused: not the approved network target:` with the reading and the
difference, or the tool that failed, and exits 2. It stops at the first failed read. The reads
use the runner's own system and partition name settings, so a misspelling there fails a read and
shows as `could not be read`. A misspelled name inside `LIVE_TEST_NETWORK_TARGET_JSON` shows as a
difference; for `network-core` preflight refuses it before any read and exits 1. Correct the setting or the system and run preflight again. `--skip-hardware` cannot
check the target: it says `network target NOT checked`, and its exit code says nothing about the
target.

Preflight predicts. Only the run decides — an arm can SKIP where preflight said
RUNNABLE, because it checks preconditions against hardware at dispatch.

## 2. Run the authorized window

Each run needs explicit operator authorization for its candidate, arms, mutations and
VIOS access. A PR or release epic is not a hardware grant. Use a clean non-default
candidate worktree at the full SHA. Preserve prior runner results/sidecars outside the
attempt; the command refuses stale outputs. Never run concurrent arms.

Set both `LIVE_TEST_ENV_HMC_RELEASE` and `LIVE_TEST_ENV_HARDWARE_FAMILY` in the
supplementary live settings file, and export a valid `HMC_SCHEMA_VERSION`. These
existing observation settings are required for a release window, including its dry
run; otherwise MCP evidence cannot be emitted. Preparation refuses before dispatch
and names the missing setting without printing its value.

The operator supplies an external format-1 JSON verification plan with exactly
`format_version`, `candidate`, `arms` and `requirements`. Each requirement has an
`operation`, `scenario` and nonempty `assertions` array. Operations exactly cover the
core table in the tested candidate's ADR 0454, without a hard-coded count; scenarios
and assertions describe actual required postconditions. The operator selects the requirements. Keep both
`st46-partition-profile-lifecycle` with `fresh-profile-saved` on `lpar_profile.save_current`
and `st77-product-netboot` with `network-boot-started` on `lpar.power_on`. Overwriting a
profile and entering firmware with a normal activation cannot supply those proofs.

The offline matrix test
`test_source_backed_release_route_qualifies_only_complete_generated_evidence`
covers the 45 operations with the following arms, listed in release-window order.
The window runs only the selected arms.
`round2`, `network`, `lpar-config` and `storage` come first, followed by
`vmedia`, `sriov`, `dedicated`, `lpar-power`, `logical-workflow`,
`partition-profiles` and `lpar-netboot`. ST9 and ST40 each check applied resources
before mutation.
Check every arm's runbook and mutation list before authorizing the window. Require
nonempty reference codes on the inventory target, a supported disposable ISO and
restorable boot order, scratch capacity, a system for the [adapter inventory](#the-inventory-reads),
and a separate [running guest for ST39](#running-guest-release-verification).
Use `st39-lpar-config` on `boot_order.set` with `pending-boot-string-read-back`.
Require that same scenario on **both** `lpar.dlpar_mem` and `lpar.dlpar_proc`
with all seven assertions on each operation.

- `small-change-read-back`, `large-change-read-back`, `no-op-accepted-unchanged`
  and `empty-request-refused` on inactive scratch.
- `runtime-increase-read-back` and `runtime-restoration-read-back` on the guest.
- `independent-recovery-passed` from the private recovery receipt.

The standalone SMS diagnostic cannot qualify. A refusal, skip, partial arm,
missing readback or unsuccessful recovery holds the window.
Keep `storage` in the verification plan. Check the authorization for
`storage-core` and the intended client, system and volume group. The window runs
`scripts/live_test_preflight.py --group storage-core` and
`scripts/live_storage.py --core` for ST0, ST3 and ST40 only. ST42 stays outside
the release even when scratch settings are present. No physical volume release
is needed. Prepare the [inactive client with an applied configuration](#the-storage-arm).
Its one disk cycle must pass: create, map, the refused mapped deletion, detach and delete, then
the last comparison with the baseline. A release window shows no evidence for
`hmc_attach_disk_to_lpar`. The separate `storage-attach` arm tests it, and so does the full
`storage` arm. Neither is a release check.
The runner never applies a profile.

Preserve prior results outside the checkout before starting. The window uses
`test-results-storage-core.json` for independent recovery and filtered evidence.
Keep it and `test-results-storage-core-observations.json` private. If automatic
recovery stops, use `scripts/live_test_recovery.py --results test-results-storage-core.json`
under the recovery procedure below, including after a failed attempt. Only a
complete `storage-core` matrix can satisfy the plan's `storage` arm. A `storage-core` file of an
earlier version, with both disk cycles, cannot. The standalone `storage` and `storage-attach` runs
and their results remain separate.

Keep `partition-profiles` in the verification plan. Its release authorization
must name `partition-profiles-core`, the system, agent, inactive disposable LPAR
and exclusive writer window. Check the two-write limit. The window preflights
`--group partition-profiles-core` and runs `scripts/live_profiles.py --core`.
Use the [saved-profile configuration](#saved-partition-profile-lifecycle-1724)
with `LogicalPartition` and exactly one ownership stamp for the effective agent.
The memory setting applies only to the standalone lifecycle.

ST46 lists and reads the originals, saves once under a fresh random name and
checks the terminal job against that name and LPAR. After contained readback,
it rechecks the profile identity, document and ETag before deleting that UUID.
There is no patch, overwrite, copy, default change, activation or retry.
Require the original profiles, ownership, default and sync to remain intact.

Preserve all three private files together outside source control.

- `test-results-partition-profiles-core.json`
- `test-results-partition-profiles-core-observations.json`
- `test-results-partition-profiles-core-recovery.json`

Both ST46 routes reserve a private `*-st46-pending.json` marker before publishing
a completed report or recovery proof. If the marker remains, preserve it with
the other files and stop for manual reconciliation. Removing it can make an
incomplete publication appear eligible.

Independent recovery follows the attempt, including failures. If it never
started, use `scripts/live_test_recovery.py --results test-results-partition-profiles-core.json`
under the recovery procedure. Recovery reserves a held receipt before reading
the files, then checks the live job and restored baseline. Only the first
successful check of the original files can supply a passing receipt. On failure
or interruption, stop and reconcile manually with the window operator. Keep
the receipt. An incomplete or inconsistent journal cannot authorize diagnostic
reads. The operator must arrange manual read-only reconciliation of the target,
originals, scratch state and any known jobs. A later clean read cannot clear
that attempt. Generate filtered evidence only after successful recovery.
The core matrix must contain list,
read, fresh save and guarded delete in order. The standalone seven-stage
lifecycle cannot qualify the release.

Keep `dedicated` in the verification plan. The window preflights
`--group dedicated-core` and runs `scripts/live_dedicated.py --core`, which only
reads. It needs `LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME`, and no slot has to be spare.
The route reads the ports of the first adapter that system lists in SR-IOV mode, so
that adapter must have at least one logical port. Each logical port must name a
listed physical port of the adapter as parent. A failed, skipped or empty read holds
qualification, except that no partition needs a vNIC.
Keep `test-results-dedicated-core.json` and its `-observations.json` file private.
The full dedicated arm changes slots, stays a separate test and cannot qualify the release.

Keep `network` in the verification plan. The window preflights `--group network-core` and runs
`scripts/live_network.py --core`: the subtask 2 reads, and one network and one client network
adapter that are added and removed on the approved VLAN and switch. It writes to no storage
adapter or label and runs no refusal test.
`LIVE_TEST_NETWORK_TARGET_JSON` is required. Check the `approved network target` entry in the
authorization: it holds the HMC, system, partition, switch and VLAN of the run. A changed setting
needs a new authorization. The window compares the setting with that entry before it starts the
arm, and the target saved in the results after it. When it says that the results do not show the
authorized target, do not use that attempt's evidence, and inspect the target that the results name.
Every step must pass; a failed, skipped or repeated one holds qualification, but an inventory
listing may be empty, except the switch listing.
Keep `test-results-network-core.json` and its `-observations.json` file private. The
[full network arm](#the-network-arm) is a separate integration test and cannot qualify the release.

Keep `lpar-power` in the verification plan. The window preflights
`--group lpar-power-core` and runs `scripts/live_lpar_power.py --core`. That route
creates one partition directly, activates it to firmware, checks console release and
shutdown, and proves it absent after the delete. It needs
`HMC_AUTHORIZE_POWER_OPERATIONS=true`, but no volume, spare slot or profile-writer window.
Every step must pass; a failed, skipped or repeated one holds qualification.
Keep `test-results-lpar-power-core.json` and its `-observations.json` file private.

Before the window, check that no `hmcpctl-live-pwr-*` partition or `lppwr*` volume remains
from an earlier run. Run `scripts/live_test_recovery.py` on the latest saved results file
of the `lpar-power-core`, `lpar-power`, `provision-boot`, `native-ubuntu-boot-started`,
`native-rocky-boot-started` or `logical-workflow` arm and require exit 0. The file of an
interrupted run always exits 2; for that one, require a report without a STRANDED or NOT READ
line. For a file without a `partial` marker, follow
[step 4](#4-confirm-the-system-is-clean).

Exit 0 is proof about volumes only when the file names the volume group that holds them. The core
route needs no group, so its file can name one that no VIOS lists. The report then has a
`NOT CHECKED  volumes` line and can still exit 0. In that case, and for an interrupted run whose
report has that line, also run recovery on the latest file
that names the real group, or read each group that an earlier run used, on each VIOS, and require no
`lppwr*` volume: `viosvrcmd -m <system> --id <VIOS id> -c 'lsvg -lv <group>'`.

When none of these arms has run on this system there is nothing to check. The core route stops on a leftover partition,
but it does not look for a volume, and its recovery would report the old one.
The [provisioned cycle](#the-lpar-power-arm) is a separate integration test and cannot
qualify the release.

Keep `vmedia` in the verification plan. The window preflights `--group vmedia-core` and
runs `scripts/live_vmedia.py --core`: subtasks 16, 18, 19 and 22. That route uploads the
ISO once, checks that a second upload under its name is refused, and deletes it. Then it
creates, mounts, unmounts and deletes one blank medium.
It never creates, resizes or deletes a repository, changes a boot order or powers a partition.
Before the window, and before you arrange a repository or move an old results file aside, check
that no medium remains from an earlier run.
Run `scripts/live_test_recovery.py` on the latest saved file of each of the
`vmedia-core`, `vmedia-repository`, `vmedia-boot` and `vmedia-media-change` arms, and of the
former `vmedia` arm, and require exit 0, with these exceptions:

- The file of an interrupted run always exits 2. Require a report without a STRANDED or NOT READ line.
- A file without a `partial` marker also exits 2. Follow [step 4](#4-confirm-the-system-is-clean).
- The [vmedia arm](#the-vmedia-arm) section names the files that keep a NOT READ line.
- Recovery cannot list the media of a volume group whose repository is gone, and reports NOT READ.
  Read the group with `hmcpctl storage get-media-repo <VIOS> --vg <group> --system <system>`. Accept
  the line only if that command succeeds and shows no repository, and record its output.
- A file can report `media repository unconfirmed`. Settle it as the vmedia arm section says.
  An older `vmedia` or `vmedia-media-change` file reports it for any repository that its rows do
  not prove to be the run's, also for one that you made after the run. If yours was made later,
  record who made it and accept that one finding. Every other finding still counts.
  For such a file also find out who made any repository on the VIOS when the report is clean: one
  rerun of the older arm can remove every trace of a create that failed or was interrupted.
- `media repository left` means that the file claims a create that passed. It shows no delete
  after it, or a read that still showed the repository after the delete. A file cannot show a delete
  made by hand or with another copy of it. A file saved before #2560
  cannot show one that was interrupted either, and one saved before #2570 cannot show one whose
  end was unclear. So find out who made the repository before you run the printed `delete-media` and
  `delete-media-repo` commands, or subtask 22 on the file.

Also check `test-results-vmedia.json` and `test-results-round2.json` when they exist, even when they
are not the latest. A run can restore one of them, and a saved boot order in it is only announced on
the terminal.

If a run ended without saving a file, list the repository with
`hmcpctl storage list-optical-media <VIOS> --vg <group> --system <system>` and look for
`hmcpctl_live_<8 hex>` and `<ISO name stem>_<8 hex><suffix>`. The core route neither looks for
such a medium nor removes it, and its own recovery does not report it. After such a
`vmedia-repository` run, also find out who made any repository on the VIOS. After such a
`vmedia-boot` run, also check that the test partition is off, that its pending boot order is
yours, and that no medium of the run is mapped to it.

Then arrange these on the target:

- a VIOS with exactly one media repository and room in it for the ISO and then for 1 GiB;
- the ISO at `LIVE_TEST_ISO_PATH`, before you prepare the window;
- a test partition that is `Not Activated` and not in `LIVE_TEST_PROTECTED_LPAR_NAMES`.

Every step must pass; a failed or skipped one holds qualification.
The [repository and boot groups](#the-vmedia-arm) are separate integration tests and cannot
qualify the release.
Keep `test-results-vmedia-core.json` and its `-observations.json` file private.

For `media.list_mappings`, use `mounted-media-listed` in `st19-optical-round-trip`.
ST19 confirms the run medium on the intended partition before unmounting.
An expected refusal alone cannot prove deletion. Unrecognized HMC refusal
wording or a missing target holds the run. Confirm supported guard responses
before scheduling a window. The route tests recording sites
and projection offline. It supplies no evidence that any hardware is ready.

Choose an inactive disposable LogicalPartition and reserve the entire profile
writer window. Set `LIVE_TEST_PARTITION_PROFILE_TARGET`, `LIVE_TEST_PARTITION_PROFILE_KIND`,
and `LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW`. Prepare the separately authorized ST77
fixture, allowlisted boot server, VIOS access and exclusive custody as described
below. Keep all settings frozen through recovery. Use a physical private directory
outside Git, `.hmcpctl-netboot-evidence/<attempt>/`, for that one fixture and its
fresh `results.json`, sidecar, handoff and console records.

Set `VERIFICATION_PLAN` to this plan file and `WINDOW_PRIVATE` to an existing physical
mode-0700 directory outside the candidate checkout:

```sh
uv run --no-sync python scripts/run_release_window.py \
  --plan "$VERIFICATION_PLAN" --output-dir "$WINDOW_PRIVATE" --dry-run
```

Dry run validates local configuration but launches no hardware phase or output. Its
JSON contains private mutation descriptions. Save only its `authorization` object in
a private file; set `authorized` to true and explicitly set `vios_access` to true when
the listed arms include VIOS baselines. Keep the candidate, entire verification plan,
arms and mutation boundary unchanged. For the guest, storage, profile and netboot arms, check
the effective HMC TLS verification mode (`verify_ssl`) in the mutation description.
A changed mode requires fresh authorization. The authorization must match exactly.
Set `WINDOW_AUTHORIZATION` to that file, then invoke once for that authorized attempt:

```sh
uv run --no-sync python scripts/run_release_window.py \
  --plan "$VERIFICATION_PLAN" --output-dir "$WINDOW_PRIVATE" \
  --authorization "$WINDOW_AUTHORIZATION"
```

The window captures independent before-baselines, then runs each arm in named-wrapper
order: preflight → arm → recovery. An attempted arm gets recovery even after failure
or catchable interruption once its child terminates. Successful recovery precedes
after-baselines and comparison, filtered Markdown/JSON matrices and exact-candidate
coverage validation. It snapshots the authorized plan privately, so a mutable external
plan cannot weaken the final check. It creates no branch, commit, tag or publication.

Failed phases, unreadable recovery, baseline drift and missing required coverage hold
the window. SIGKILL, host loss or an unreaped child can prevent automatic recovery;
inspect retained artifacts and complete section 4 before another authorized attempt.
There is no automatic resume or rollback.

Run the ST77 window interactively. The runner selects `live_profiles.py --core`
and finally `live_lpar_netboot.py --results-file` with its private destination.
Coordinate the switch through the private ST77 procedure. After a successful boot
leave the partition Running while the operator restores the server assignment and
records `switch-restoration.json`. Type `RESTORED` only then. Wait for independent
Running recovery to pass. At the second prompt preserve the console events, obtain
separate power authority and restore the partition to its original inactive state.
Type `INACTIVE` only after restoration. The runner never performs this power-off.
A missing confirmation stops the window. Recovery still runs after aborted switch
confirmation. Review all private recovery instructions before taking further action.
The independent baseline comparison admits no exception for directed boot.

Logs, baselines, filtered matrices, the plan snapshot, coverage and `summary.json` go
in a private `window-` subdirectory. Raw results and sidecars stay private
at the ignored checkout paths except for the external ST77 pair above.
Exit 0 means the phases and coverage passed, 1 means a phase failed, and 2 means a
configuration/authorization/setup/summary failure. Inspect the private evidence; process
exit alone is not proof of clean hardware. Publish only generated filtered matrices.
History append and later exact-tag binding follow [release verification](development.md#evidence-gate).

### Named arms

The window invokes these wrappers itself. For a separately authorized manual arm,
use section 1's preflight, the named command, then section 4's recovery before producing
evidence or proceeding to another arm. Capture and compare independent baselines as
below. The table does not grant hardware or VIOS access.

| Arm | Command | Covers |
|---|---|---|
| round2 | `uv run --no-sync python scripts/live_round2.py` | subtasks 0–15 except 11 |
| vmedia-core (release) | `uv run --no-sync python scripts/live_vmedia.py --core` | subtasks 16, 18, 19 and 22; needs an existing repository |
| vmedia-repository | `uv run --no-sync python scripts/live_vmedia.py --repository` | subtasks 16, 17 and 22; needs a VIOS without a repository |
| vmedia-boot | `uv run --no-sync python scripts/live_vmedia.py --boot` | subtasks 16, 20, 21 and 22; needs one repository and powers the test partition |
| vmedia-media-change | `uv run --no-sync python scripts/live_vmedia_media_change.py` | subtasks 16, 71 and 22; a capture, not a release arm |
| sriov | `uv run --no-sync python scripts/live_sriov.py` | subtask 23 |
| dedicated-core (release) | `uv run --no-sync python scripts/live_dedicated.py --core` | subtask 29; reads only |
| dedicated | `uv run --no-sync python scripts/live_dedicated.py` | subtask 24 |
| bare-cec | `uv run --no-sync python scripts/live_bare_cec.py` | subtask 25 |
| profiles | `uv run --no-sync python scripts/live_profiles.py` | subtasks 0, 4, 10 and 15 |
| profile-artifacts | `uv run --no-sync python scripts/live_profile_artifacts.py` | subtask 43; one disposable backup, no restore |
| users | `uv run --no-sync python scripts/live_users.py` | subtask 11 |
| vios-backup | `uv run --no-sync python scripts/live_vios_backup.py` | subtask 37 |
| pcm | `uv run --no-sync python scripts/live_pcm.py` | subtask 38 |
| network | `uv run --no-sync python scripts/live_network.py` | subtasks 2 and 9 |
| network-core (release) | `uv run --no-sync python scripts/live_network.py --core` | subtasks 2 and 9, Ethernet only; needs `LIVE_TEST_NETWORK_TARGET_JSON` |
| lpar-config | `uv run --no-sync python scripts/live_lpar_config.py` | subtask 39 |
| storage-core (release) | `uv run --no-sync python scripts/live_storage.py --core` | subtasks 0, 3 and 40; the direct disk cycle |
| storage-attach | `uv run --no-sync python scripts/live_storage.py --attach` | subtasks 0, 3 and 40; the disk cycle through attach-disk |
| storage | `uv run --no-sync python scripts/live_storage.py` | subtasks 0, 3, 40 and 42; both disk cycles |
| lpar-power-core (release) | `uv run --no-sync python scripts/live_lpar_power.py --core` | subtask 41; one directly created partition |
| lpar-power | `uv run --no-sync python scripts/live_lpar_power.py` | subtask 41 |
| lpar-reconfigure | `uv run --no-sync python scripts/live_lpar_reconfigure.py` | subtask 70 |
| provision-boot | `uv run --no-sync python scripts/live_provision_boot.py` | subtask 72; powers on a partition with installer media |
| native-ubuntu-boot-started | `uv run --no-sync python scripts/live_native_boot_started.py ubuntu` | subtask 72; boots the Ubuntu launcher and records refcodes for up to 15 minutes |
| native-rocky-boot-started | `uv run --no-sync python scripts/live_native_boot_started.py rocky` | subtask 72; boots the Rocky launcher and records refcodes for up to 15 minutes |
| logical-workflow | `uv run --no-sync python scripts/live_logical_workflow.py` | subtask 73; plans, provisions, lists, reconfigures, hands off (holds and releases), powers and decommissions one partition through the workflow tools |
| vg-lifecycle | `uv run --no-sync python scripts/live_vg_lifecycle.py --results-file <private-absolute-path>` | subtasks 0 and 42; one independently released disk, or two for the opt-in extend/reduce, with durable reservation and read-only recovery |
| vg-if-match | `uv run --no-sync python scripts/live_vg_if_match.py` | subtasks 0 and 42; a scratch volume group and one stale-`If-Match` write to it |
| vdisk-resize | `uv run --no-sync python scripts/live_vdisk_resize.py` | subtasks 0 and 78; a scratch disk grown and deleted, and only when authorized a permanent one-GiB media repository growth |

Each writes `test-results-<arm>.json`. Run one arm at a time: they share a
managed system, and a concurrent run makes the recovery check in step 4
ambiguous about which run stranded what.

`scripts/live_test_runner.py` is there for anything these do not cover; see its
`--help`.

### Directed static IPv4 network boot (ST77)

Reserve one inactive partition, its attached disk, console, runner and boot entry
for the entire attempt. Arrange a private channel with the operator who controls
the boot server. The operator must attest that this partition has never booted
CentOS Stream 9 and that the interactive Fedora entry remains effective through
discovery. Stop if another activation, assignment change or loss of custody
makes this history uncertain. Confirm both installers wait for human input
before writing the disk. Keep the guest and boot server untouched by the runner.

Create a fresh mode-0700 directory outside repositories at
`.hmcpctl-netboot-evidence/<attempt>/`. Put the handoff and mode-0600 fixture
there. Set `private_results` to the canonical absolute path to its `results.json`
and `LIVE_TEST_NETBOOT_FIXTURE` to the absolute fixture path. The shared runner
reserves both `results.json` and `results-observations.json` during the attempt
and after completion. Keep the directory and earlier archives under operator
custody. The fixture includes:

- Deployed Git `commit` and `tree`, HMC `host`, exact `system`, `partition`,
  `vios` and `profile_uuid` from inventory, and `vios_name` and `profile_name`.
- Attached virtual `disk`, server adapter/target `mapping_id`, `nic_slot`,
  `scsi_slot` and `vlan`. Preserve the HMC's original UUID spelling.
- The static IPv4 `netboot` object with `adapter_mac`, `ip_address`,
  `server_ip_address`, `gateway` and `subnet_mask`, and the guest `interface`.
  Configure the authorized server in `HMC_NETBOOT_SERVER_ALLOWLIST`.
- Exact strings `initial_assignment` = `fedora` and `release_selection` =
  `centos_9le_stream`. The operator confirms `first_use_attested`,
  `exclusive_custody_attested` and `interactive_install` as JSON true.
  The effective CentOS install-tree URL comes from the private switch reply.

Verify deployed revision, independently capture the inactive inventory and
rehearse the handoff on synthetic files first. Before starting the arm, privately
save the original profile including the adapter MAC and arrange with the lab
operator to document that the protected disk remains untouched throughout
custody. The runner baseline alone cannot establish this. Keep the host awake. Allow
time for both 300-second HMC jobs, 60-second discovery settlement, five-minute
operator window, 60-second recheck, 60-second readiness, 45-second console
acquisition, 900-second capture and cleanup. From the tested checkout:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-netboot
uv run --no-sync python scripts/live_lpar_netboot.py --results-file "$private_results"
uv run --no-sync python scripts/live_test_recovery.py --results "$private_results"
uv run --no-sync python scripts/live_test_evidence.py "$private_results"
```

#### Operator handoff

ST77 records discovery intent and its distinct JobID, confirms terminal success,
then verifies that the partition is inactive with its original profile, disk
and adapters. The saved profile MAC must match the fixture and live NIC.
Wait for the private `switch-request.json` invitation.
The caller binds the original fixture and discovered slot to the attempt.
The coordinator relays its challenge on the agreed private channel. The operator
then assigns the interactive CentOS Stream 9 entry and confirms its precedence
for the same MAC, static client and boot server, with uninterrupted custody.
The coordinator submits those values under the runner's account:

```sh
uv run --no-sync python scripts/live_netboot_handoff.py "$attempt_directory" < "$private_confirmation"
```

A mode-0600 JSON response has this shape:

```json
{
  "challenge": "<challenge from switch-request.json>",
  "effective_assignment": true,
  "stage2_url": "http://source.example/install-tree"
}
```

Supply `repo_url` only for an independently confirmed package repository.
The helper publishes one response. The waiting arm validates its original
request, challenge, affirmative decision, literal URLs and five-minute deadline,
then saves the accepted reply. It rechecks the inactive inventory and exact
pending request in the original HMC session before issuing the directed PowerOn.
A timeout, cancellation or mismatch withholds the submission. A directed intent
without a matching receipt leaves the submission uncertain. Keep the reservation
and all private files on either outcome. Never retry the activation.

The console remains free throughout both HMC jobs: the HMC's netboot utility
opens the partition's virtual terminal itself, and a directed job that finds it
held fails with `REST0293` "cannot connect to". ST77 then records a fixed remedy
in its failed row and recovery output: the operator closes the terminal
(`rmvterm`) before any later, separately authorized attempt. Keep every other
terminal on the partition closed for the whole attempt.

After the directed terminal and product return, ST77 waits while the partition
reads Starting or Open Firmware, within the 60-second readiness budget, then
verifies Running and the attachment. It opens one passive console and retains
the bounded bytes, acknowledgement offset and `terminal_to_ack_seconds`.
The guest witness has three passing grades:

- `verified`: one ordered ppc64le Linux version, guest kernel command line with
  the MAC-selected boot image and complete static interface settings (the
  optional hostname in the single dracut `ip=` argument may be empty or a valid
  DNS hostname), and the CentOS Stream 9 dracut initramfs banner. The MAC in the
  boot image and `ifname=` may use either letter case; the interface name and image
  path may not. Its stage2 URL must match the operator's confirmation.
- `initramfs-only`: the console attached after the kernel printed its lines, so
  the capture holds the CentOS Stream 9 banner and no firmware or kernel lines.
  This grade does not verify the guest `ip=`, boot image or stage2 URL; the HMC
  job's verified parameters and the first-use disk are the remaining evidence.
- `installer-only`: the console attached after the initramfs banner too, so the
  capture holds no firmware, kernel or banner lines but holds the post-switch-root
  `Welcome to CentOS Stream 9!` followed by the CentOS Stream 9 anaconda start
  line. It shows the installer reached stage 2 on a partition whose first-use disk
  holds no CentOS install. Like `initramfs-only`, it does not verify the guest `ip=`,
  boot image or stage2 URL.

A capture holding only one of the two kernel lines, even with the banner, is
`missing`: the kernel prints them together, so the console saw one and should
have seen the other. The welcome line without the anaconda line is an installed
system's boot and is `missing` only when no earlier marker grades the capture
`verified` or `initramfs-only`; the banner then keeps its own grade. An anaconda
line for another release, a welcome line naming another release with a release
number (including another CentOS Stream release), a repeated line or one out of
order is a contradiction. So is any `anaconda <token> for <text> started.` line
whose version token does not start with a digit or leaves the dracut version
alphabet, such as `anaconda v34 for CentOS Stream 9 started.`. Firmware lines
without the kernel lines, contradictory sources or release failure also leave the arm incomplete.
When a `missing` result follows a late acknowledgement, `terminal_to_ack_seconds`
shows how late. No installer input is part of the procedure.

#### Recovery and restoring the operator assignment

After any invitation, contact the operator even when the reply timed out.
Inspect the effective boot entry. When safe for the running guest, the operator
restores Fedora or confirms that the original assignment remained effective.
Record this private testimony under the runner account in mode-0600
`switch-restoration.json` in the original directory, with `attempt` and
`baseline_sha256` copied from the invitation and `assignment` equal to
`restored`, `unchanged` or `outstanding`. Keep custody when restoration
is unknown. After a reply or accepted switch, an unchanged report leaves restoration
outstanding until the operator confirms that Fedora is effective again. This note records what the operator observed on the boot server.

Always run the named recovery, including after failure. It compares attached
storage, NIC and power state, rechecks known HMC job receipts and reports guest,
console and restoration outcomes.

Immediately after recovery, capture the HMC console events for the attempt
before the HMC's event log rolls over, which can take only days. Over the
runner's HMC CLI account, run `lssvcevents -t console -i <minutes>` with the
minutes elapsed since the attempt began. Write the output to a mode-0600 file in
the attempt directory. It names terminal sessions and partitions, so never
publish or transcribe it. A possible directed submission spends the
first-use opportunity. A later trial requires a separately qualified signal
and fresh authorization. Keep raw receipts and console data private. Publish
only the commit-stamped, filtered evidence from the evidence script.

#### If the original boot service is unavailable

Keep the failed result and the historical assignment hold, even if the service
is retired. A timeout proves neither restoration nor safety. End the reply
exchange. When safe, let the child finish its bounded wait and exit before
recovery. Cancellation can leave a partial report and requires reconciliation.
Record `outstanding` explicitly if the assignment cannot be verified.
Keep the original private directory intact.
Never redirect recovery to a replacement. If the release window already ran
recovery before the testimony was recorded, preserve that failure. Once both
the child and reply exchange have stopped and the note is in place, repeat
only the read-only recovery command above against the original results for
updated guidance. Leave the release window on hold.

Recovery still exits with an unresolved assignment. It offers **operator review
only** for a failed attempt ending at a verified invitation. It checks the
original fixture and attempt binding, successful discovery and MAC-selected
location, pending console, unanswered invitation, outstanding report and
independent job and inactive inventory readback. Duplicate report fields or an
unexpected observations file also block this path. Stop and reconcile any gap,
contradiction, drift or possible effect. A reply, a durable `switch-accepted.json`
even without its checkpoint, or any directed intent rules out this path.

Under [ADR 0463](adr/0463-release-evidence-reuse.md), the operator must verify
all of the following privately before considering a separate attempt.

1. Trace the original receipts and operator records through the interruption.
   Verify uninterrupted custody, no acceptance or directed intent, no other
   activation and continued first-use eligibility. Independently compare the
   saved profile including its MAC, live adapters, inactive partition and
   protected disk and mapping against the original baseline. A matching
   attachment alone cannot establish that the disk was untouched.
2. Obtain evidence from the lab operator that the old service cannot answer
   or influence the replacement boot, even if it returns. Check the effective
   network path and assignment precedence for the actual client and MAC.
   A different server address alone cannot prove isolation. Verify the
   replacement's effective Fedora starting assignment, directed CentOS boot
   capability, interactive installers and a working path to restore Fedora.
3. Stop if any proof is missing. Require a fresh baseline, explicit new
   authorization and a new private attempt directory. Repeat preflight, the
   switch decision, restoration and independent recovery for that attempt.
   Preserve the original failure and hold separately.

This review cannot authorize a boot or provision a service. The current release
procedure remains in force pending #2344.

### Reading the output

Rows print as they complete. **Row subtask ids go up to 42, while the ids you
can dispatch are 0 to 25 and 37 to 42.** That is not a bug: subtask 24 dispatches the whole
dedicated arm, and the arm records its internal phases as rows 26 through 34,
plus its io_slots scenario as row 36. A row numbered 31 is part of the arm you
asked for. Subtask 25 dispatches the
bare-cec arm, which records its own steps as row 35. It reuses the dedicated
arm's baseline, fixture-create and cleanup steps, so rows 29, 30 and 34 appear
in a bare-cec run too, with their dedicated-arm wording. The read-only
`dedicated-core` group dispatches 29 itself and writes no other row. Subtask 37 is the
vios-backup arm, and its rows carry its own id. Subtask 38 is the
pcm arm's, and it SKIPs in any other selection. Subtask 39 is the lpar-config
arm's, and it SKIPs in any other selection too. Subtask 41 is the lpar-power arm's, and
it runs only in the `lpar-power-core` and `lpar-power` groups.

A SKIP is a result, not a failure. An arm SKIPs when a precondition is absent —
an out-of-envelope system, no unassigned slot, a capability the HMC refuses —
and that is the arm working.

### The inventory reads

Before it selects a slot, the dedicated arm reads the system's I/O and SR-IOV
inventory and records each read as an observation, scenario
`st29-pcie-inventory` (#630). It reads the slot listing twice (all slots, then
the `eth` class), the SR-IOV adapters, and the physical and logical ports of the
first adapter in SR-IOV mode. It also reads the vNICs of the first partition the
system lists one for. Every read is read-only, and none of them decides what
the arm selects or mutates. An empty SR-IOV or vNIC listing records an
`(empty)` row and no observation. No adapter in SR-IOV mode SKIPs the port
reads. The bare-cec arm
reuses the dedicated baseline without these reads.

`scripts/live_dedicated.py --core` runs these reads alone for a release. It reads
the slot listing first, refuses every call that is not a read, and works when every slot
is owned. The reads and their checks are the same.

The release-window command owns its independent before/after baseline sequence.
For an authorized manual arm, capture outside the repository before mutation and
again after recovery, using the same system and VIOS selectors:

```sh
uv run --no-sync python scripts/live_test_baseline.py capture \
  --system sys-R1 --output "$WINDOW_PRIVATE/before.json" --dry-run
uv run --no-sync python scripts/live_test_baseline.py capture \
  --system sys-R1 --output "$WINDOW_PRIVATE/before.json"
# Run the authorized arm and its recovery check, then:
uv run --no-sync python scripts/live_test_baseline.py capture \
  --system sys-R1 --output "$WINDOW_PRIVATE/after.json"
uv run --no-sync python scripts/live_test_baseline.py compare \
  "$WINDOW_PRIVATE/before.json" "$WINDOW_PRIVATE/after.json"
```

`sys-R1` is an anonymous system selector; replace it with the authorized system.
Use an existing private directory and new filenames. Capture reads system identity,
partitions/states, slot owners, every profile's `io_slots`, and SR-IOV adapters and
physical/logical ports. Add the same repeated `--vios-id ID` arguments to both captures
for authorized VIOS partitions; without them manual capture does no VIOS-side reads.
VIOS capture includes identity, vSCSI mappings/backing resources, volume groups and
volume rows. `--profile NAME` uses normal connection configuration and precedence.
VIOS capture refuses surrounding system-name whitespace and UUID-shaped system or
partition names because the shared resolver cannot distinguish them from resource UUIDs.

Keep other changes quiescent during these sequential reads. Dry-run opens no connections.
Snapshots contain private identifiers, are created mode 0600, and stay local; inherited
transport diagnostics also need redaction before publication. Existing files and symlinks
are refused. Validation rejects incomplete/malformed evidence. Comparison ignores row and
profile-slot ordering but preserves structural identity, UUIDs and state. Exit 0 means
capture succeeded or snapshots match, 1 means drift, and 2 means unreadable/incomplete
evidence. Comparison prints category names only. Drift or unreadable evidence holds the
window for operator inspection and recovery; the baseline script never mutates hardware.

### The io_slots scenario

After its reassign, the dedicated arm answers the #912 profile grammar
questions on its own fixture: row 36. It adds a second slot with
`is_required=1`, adds and removes a third through the assign and unassign
operations, removes the `is_required=1` slot with `//0`, then removes the last
and expects the profile to read `none`.

- It takes **two more slots** than preflight names: the first two, other than
  the arm's own, that no partition owns and no partition profile lists. Only the
  fixture's profile lists them, and only while the scenario runs.
- It SKIPs when `LIVE_TEST_DEDICATED_PCIE_DRC_INDEX` is set, because a pinned
  run mutates only the slot it names, and when fewer than two such slots exist.
- A failed step ends the scenario. The arm then removes the slots it added, and
  its cleanup deletes the fixture only when the profile is back at the baseline.
  Otherwise it prints a manual-recovery row, as for any other drift.

### The profiles arm

The profiles arm verifies the partition-property, profile, memory-pool and
affinity operations (#627). Subtask 4 also reads the shared processor pools and
compares the configured ones with `lshwres -r procpool`, read-only (#1975, ADR 0375).
Subtask 10 changes each property it tests and
restores the value it read just before:

- the test partition's description;
- the first VIOS's `msp` flag;
- the processor compatibility mode of the test partition's default profile,
  unless ST0 read its `sync_curr_profile` as 1: the HMC refuses a profile change
  then, so the arm records the round trip as SKIP (subtask 15 skips its restore
  of that mode in every arm on the same condition);
- its `sync_curr_profile` setting, which it touches only while the partition is
  `Not Activated`.

It is the only arm that runs the system-wide profile backup and type-3
merge-restore. It backs up to `hmcpctl-live-st10`, a file in the HMC's
`/var/hsc/profiles/<serial>/` directory. That file stays there and is
overwritten by the next successful backup. The restore runs only when this
run's backup succeeded and both of its `lssyscfg` reads before the restore
passed; otherwise the arm records it as skipped.

The restore resets a not-activated partition's `resource_config` from 1 to 0,
even though it merges a backup taken moments earlier, so its observation fails
on that side effect. The arm then re-applies each such partition's current
profile, which leaves it `Not Activated`. A partition it cannot re-apply (no
current profile, a refused apply, or no `resource_config` in the read after
the restore) is a FAIL row marked `MANUAL RECOVERY REQUIRED` that names the
partition and the `chsyscfg ... -o apply` command to run.

If a run stops partway, restore by hand what it may have left changed. Use
the values in the run's baseline, `artifacts.lp3_baseline` in its results
document, which an interrupted run still writes:

- `chsyscfg -r lpar -m <system> -i "name=<lpar>,description=<original>"`
- `chsyscfg -r lpar -m <system> -i "name=<vios>,msp=<0|1>"`
- `chsyscfg -r prof -m <system> -i "name=<profile>,lpar_name=<lpar>,lpar_proc_compat_mode=<mode>"`
- `chsyscfg -r lpar -m <system> -i "name=<lpar>,sync_curr_profile=<0|1|2>"`
- `chsyscfg -r lpar -m <system> -o apply -p <lpar> -n <profile>`, for a
  not-activated partition whose `resource_config` the restore left at 0

If the restore itself failed or was interrupted, review the profiles before
anything else, then restore them with
`rstprofdata -m <system> -l 1 -f hmcpctl-live-st10`. Do not run the arm
again until the profiles are confirmed: its next backup overwrites that file.

### The users arm

The users arm verifies the user, task-role, resource-role and remote-access
tools (#632). It is the only arm that creates an HMC user, and HMC users are
global to the console, not to a managed system.

- It reads the user list, the task and resource roles, and the console's
  LDAP/Kerberos settings. It never writes remote-access settings.
- It then creates one user named `hmcpctl-live-<8 hex>`, with the `hmcviewer`
  task role and web and SSH remote access disabled. The password is generated
  in the run and never printed or written. The arm reads the user, changes and
  then clears its description, and deletes it by UUID.
- It creates nothing while any `hmcpctl-live-` user already exists: run the
  recovery check below first.
- Keep its terminal output private. If the HMC refuses the create and echoes the
  request, the in-process server logs that error, password included, to stderr
  before the arm can scrub it.
- An interrupted run can leave that one user. The recovery check names it by its
  prefix; remove it with `rmhmcusr -u <name>`.

`LIVE_TEST_TEST_USER_NAME` is retired. A `.env` that still sets it loads with a
notice; delete the line.

`LIVE_TEST_NETWORK_TEST_LPAR_NAME` is retired too: subtask 9 no longer uses a
network-test partition (#1361). A `.env` that still sets it loads with a notice;
delete the line.

### The network arm

The network arm verifies the virtual-network, client-adapter and VIOS-label
operations (#629). Subtask 2 only reads. With the optional approved target set, it
ends with that target's reads and one `network target` row, PASS or FAIL with the
difference. A FAIL there does not stop the run: subtask 9 makes the same check on
its own reads before it writes. Subtask 9 runs only in this arm and, for its Ethernet
steps, in [network-core](#the-ethernet-only-group-network-core); round2 and `all` skip it. Each round trip reads its own baseline first, re-reads after
every change whatever the call returned, and verifies restoration:

- **Preconditions.** Before mutation, the filtered `lssyscfg -r lpar` read must
  return exactly one row for the configured name with a positive partition ID,
  state `Not Activated` and `resource_config` equal to `1`. The arm also resolves
  the managed system and scoped partition UUIDs. Any reported partition name,
  ID or state must agree with the CLI row. Client adapter create responses and
  listings must match this partition whenever they expose `LocalPartitionID`.
  A collision requires a coded
  refusal of the intended PUT (HTTP 400 or 409). The duplicate VLAN probe also
  accepts HTTP 500 REST019E with the single bracketed HSCL3685 for the selected
  VLAN and unique switch name, omitting a terminal `(Default)` inventory suffix.
  The independent network listing must remain unchanged.
  The unknown adapter probe requires HTTP 404 on the exact DELETE for the absent
  UUID, either bare or with the REST000B invalid-URL diagnostic, and an unchanged
  independent adapter listing. Unexpected drift after a refusal stops automatic
  cleanup for operator inspection. Only the vSCSI collision PUT also accepts
  HTTP 500 REST0126 with the single duplicate-adapter diagnostic for the occupied
  slot and unchanged client placements. The label probes require a completed
  nonzero SSH exit and the expected coded response. For the duplicate vFC group
  label, the exact command with exit status 1 and HSCLC3A2 naming the label
  also qualifies with unchanged group inventory. Other diagnostics fail the probe.
  The adapter and label round trips also need exactly one VIOS with a
  vSCSI server adapter toward the test partition (the serving VIOS); otherwise
  only the VLAN round trip and the refusal tests run. A bad vSCSI listing (blank,
  malformed or contradictory) stops ST9 before the VLAN round trip. The test partition also needs
  an applied current configuration: `lssyscfg -r lpar -F name,state,curr_profile,resource_config` must read
  `resource_config` `1`. At `0` every adapter add is refused with REST0269, even while
  `curr_profile` names a profile; the ST10 profile restore is one known way to reset it.
  Applying the profile once (`chsyscfg -r lpar -m <system> -o apply -p <partition> -n
  <profile>`) is the operator's decision for the window; the arm never applies it.
- **VLAN.** It creates `hmcpctl-live-vlan<id>-<8 hex>` on the first VLAN in
  `LIVE_TEST_VLAN_RANGE_START`–`END` that no network uses, on the lowest-numbered
  virtual switch that carries a VIOS trunk adapter (read through `hmc_list_vios`). When
  no listed switch has one, or the trunk adapters cannot be read, the VLAN round trip
  SKIPs with that reason and never falls back to an untrunked switch. With the optional
  `LIVE_TEST_NETWORK_TARGET_JSON` (see `.env.example`) it uses only that switch and VLAN,
  and subtask 9 first confirms from fresh reads that the HMC, system, partition, switch
  and VLAN are the ones named there. Otherwise a `network target` FAIL row says which
  reading differs and nothing is written. The arm's earlier checks can end the subtask
  before that, with their own SKIP or FAIL row and no write: a partition that is not
  inactive is a SKIP. Recovery exits 2 after a refusal if a saved system,
  partition or VIOS row was failed, incomplete or contradictory, or if the target names
  another system than the run. Once the target is confirmed, the Ethernet calls name the system and partition by the confirmed UUIDs, and
  the switches are listed again before each network or adapter create. If the approved ID
  no longer has the confirmed switch, a `network target` FAIL row says so, that create is
  not sent and the run removes the network it added if a fresh read still shows it
  unchanged. A new network or adapter counts as the run's only if its switch ID and switch
  link are the confirmed ones. Anything else is left with a manual-recovery row. The arm adds a client
  network adapter on that VLAN to the test partition, removes it, then removes its own
  network. Any other network on that VLAN is reported, never deleted.
  After the add and again after the removal, ST9 reads the partition with `lssyscfg` and
  `hmc_get_lpar`. Both must still show the same partition, `Not Activated` and with
  `resource_config` `1`. If not, a `network partition (after add)` or `(after removal)`
  FAIL row says what differs, and ST9 writes nothing more to the partition. After the add,
  the run's adapter and network both stay, and one manual-recovery row names them:
  inspect the partition before removing either. After the removal the adapter is gone, and
  the run removes its network if the client-adapter read described below allows it.
  The single adapter create sends only the partition, `port_vlan_id`, `virtual_switch_id`
  and the system: the request the October 2026 pass sent. It sends no optional creation
  field (ADR 0315). #1864's capture showed the policy fields accepted, and a complete VSI
  profile refused with HSCLB021 from the serving VIOS, which has no VSI manager here.
  Credit requires an accepted create and independent contained identity readback with
  the run's `PortVLANID` and the selected `VirtualSwitchID`. A switch
  mismatch or missing switch stops before cleanup. Client-network listings require a
  complete HTTP/Atom envelope: HTTP 204, blank bodies, `Link`/`Content-Range` headers,
  XML `next` links in any case, or ambiguous entries are errors;
  a positively complete empty feed remains an empty list. Refusal or missing evidence
  leaves qualification failed or unevidenced. Cleanup deletes only that verified fixture UUID once, after
  a fresh read proves unchanged baseline placements plus exactly that fixture on its
  selected switch.
  Acknowledged deletion and independent baseline equality must precede later writes.
  Drift or uncertain creation, verification or deletion stops subsequent effects and
  records manual recovery, retaining residue rather than inferring cleanup. When that
  stop leaves a fresh read of the test partition's client adapters showing none on the
  run's VLAN (every `PortVLANID` and `TaggedVLANIDs` parsed), the run still deletes its
  own networks before stopping; otherwise the networks are retained for manual recovery.
  Foreign adapter UUIDs are never additional deletion targets. Use the existing preflight,
  `scripts/live_network.py` and mandatory read-only recovery commands above; no new arm,
  activation or second adapter create is added.
- **Refusal tests.** They run only after the round trip above is shown fully removed.
  If the round trip started and did not get that far, a `refusal tests` or `remaining round
  trips` SKIP row says so. A refusal before it, such as an unmet precondition or a `network
  target` FAIL row, has only its own row. The tests' results do not affect the round trip or
  its cleanup.
  `duplicate_vlan_test` creates the run's network again, tries a second network on the same
  VLAN (expected refused; deleted if not) and removes what it added.
  `unknown_uuid_test` deletes an adapter UUID that does not exist (expected refused). If the
  adapter listing changed or the refusal is not the expected one, ST9 stops with a
  manual-recovery row and restores nothing. ST9 does not read the partition's state again
  before these tests or the round trips below.
- **vSCSI and vFC clients.** Each first tries an add on the virtual slot the
  test partition's own vSCSI client uses (expected refused), then adds a client
  adapter to the test partition paired to the lowest server slot of the serving
  VIOS assigned to the test partition (a slot open to any partition is never
  used). Before the add, before the delete and after it, the REST and the native listing
  must agree on the partition, the VIOS, both slots of each of the partition's adapters and
  any complete vFC port pair. ST9 deletes only the UUID that both prove to be its own new
  adapter. A collision that is not cleanly refused, an unproven or changed fixture, or
  listings that disagree stop ST9 with manual recovery. The row says what differs. No other
  adapter is ever a deletion target. The VIOS's
  server adapters and the test partition's storage mappings must be unchanged
  afterwards. With no such slot, that round trip SKIPs. Each vFC add
  takes a WWPN pair from the system's pool.
- **Labels.** Before changing either label, ST9 checks the serving VIOS name,
  partition number and UUID against the mapping and scoped inventories. It
  verifies all FC ports on that VIOS, vFC group memberships and available group
  names. Missing or disputed evidence, a present `fcs9999`, an occupied test
  name or an original label it cannot restore exactly skips both exercises.
  ST9 sets `hmcl-<8 hex>` on the first FC port, expects refusal on `fcs9999`,
  removes the test label and restores any nonempty original. It creates a vFC
  group of the same name containing only the serving VIOS, expects duplicate
  creation to fail, appends `-r` within the 16-character limit and removes the
  verified renamed group. It checks ownership and both complete inventories
  after each request, including refusals, and again before group removal.
  Drift, missing readback or an unexpected outcome stops label writes. Inspect
  the affected ports and groups against the private baseline and final rows.

A reversal that fails or cannot be confirmed is a FAIL row marked
`MANUAL RECOVERY REQUIRED`, and nothing after it runs. The arm ends with one
`network baseline compare` row per baseline it read.

Recovery gives exit 2 if a `refusal tests` row is altered, repeated, out of place or
contradicts the saved create and delete rows, or if it is missing after a failed create.

For subtask 9, recovery checks the test VLAN (`artifacts.test_vlan_id`) for
networks and compares the test partition's client network, vSCSI and vFC
adapters with their baselines. Inspect the named VIOS, FC ports, group names
and memberships against the private baseline, final and current observations.
Check any `hmcl-*` groups separately. Disputed evidence, including a mismatch
between mapped slots and the serving adapters, gives exit 2. A saved change
alone does not show current residue. Subtask 2 only reads.

If ST9 wrote a port label, recovery also compares the saved label rows with the steps ST9
takes: first those of the port, then those of its vFC port group. The group's complete
record must stay the same from its creation to the read before its removal. Only the
rename may change it, and only its name.

- Exit 0 needs rows that match those steps, a proven restoration of the port, a proven
  removal of the group, and final and current inventories that equal the baseline.
- Exit 1 needs rows that match those steps and a current difference from the baseline. If
  ST9 stopped early, its last, final and current reads must also agree on what is left: the
  label on the port, or this run's group, `hmcl-<8 hex>` with or without `-r`.
- Anything else gives exit 2. That includes a missing, extra or contradictory row, a
  write that the live runner rejected before sending it, a failed write that left nothing
  behind, and a group of another kind that now holds this run's group name.

When a label check gives exit 2, recovery names every port and group that ST9 may have changed,
even if a read failed: either as a finding or in the line that ends in `ST9 may have changed
them`. Inspect each one on the named VIOS against the private baseline. Some may turn out to be
unchanged. A results file that lost or changed saved rows can leave a name out. If it lost its
baseline, its network rows and its warning, the line can also hold the label of an earlier run.
If it lost part of the port baseline, the line can hold a port that ST9 did not write. For such
a file, or if that line is missing or says the VIOS is not verified, compare by hand the
private baseline, the saved port and group reads, the final rows and the `network round trip`
warning if there is one.

Recovery also checks every native vSCSI and vFC listing that ST9 saved, and one fresh
listing of each kind, by the rule ST9 uses. A bad one gives exit 2, and the message
names the saved row or the fresh listing to inspect. A bad saved row keeps that file at
exit 2 after a repair. The message then also names each fresh listing that is bad or
could not be read. If ST9 never managed to list the vFC adapters and recovery cannot
either, recovery relies on the REST comparison and can exit 0 without a message.

Recovery then compares the REST and the native listing of each kind, by the rule ST9 uses:
the saved pairs at the baseline, after the add, after the delete and at the end, and the
two fresh ones. Exit 2 follows if a pair disagrees, if an adapter no longer shows its
baseline port pair, or if ST9 tried to add an adapter and its baseline is not saved. The
message names the partition, kind and moment. Inspect both listings before any repair. If
only the fresh pair disagrees, another user may have changed an adapter between the two
reads, so run recovery again. A saved pair that disagrees keeps that file at exit 2.
A `MANUAL RECOVERY REQUIRED` row that says `ownership not proven` may name an adapter left
in place, but only by the UUID its creation reply claimed. Leave that adapter alone unless
the REST listing shows this UUID now and not at the baseline, and both listings show the
slot and server end of that reply. The native listing has no UUIDs, so match it by slot.

#### The Ethernet-only group, network-core

`scripts/live_network.py --core` runs the subtask 2 reads and then only the **VLAN** step
above (#2541). A release window runs this group for its `network` arm. A clean run sends four writes: it creates one network, adds one client network
adapter to the test partition, deletes that adapter and deletes that network. It runs no
refusal test, adds no storage adapter and changes no label.

- **Target.** `LIVE_TEST_NETWORK_TARGET_JSON` is required and must name `LIVE_TEST_SYSTEM_NAME`
  and `LIVE_TEST_LPAR_NAME`. Without that, preflight and the runner refuse before they contact
  the HMC. With it, fresh reads must still show the target before the first write.
- **Preflight.** `--group network-core` names the approved VLAN and switch, and says what is
  not changed.
- **Results.** The run writes `test-results-network-core.json` and starts only when neither that
  file nor its `-observations.json` file exists. Keep both private. It exits 1 if any step
  failed or was skipped.
- **Recovery.** It finds the system by the approved UUID, as described for the `network` arm in
  [step 4](#4-confirm-the-system-is-clean). It looks for networks on the approved VLAN, or named
  `hmcpctl-live-vlan<id>-*` for it, and compares the client network adapters with the saved baseline. Without a baseline
  it reports any client network adapter on that VLAN. A network there may belong to someone
  else, for example if the run was refused because the VLAN was in use: check its name before
  you delete it. Exit 2 follows for an interrupted run and for a file
  - whose group and subtasks disagree, or that does not say whether the run completed;
  - that lost the rows of a subtask, the target or, after a write, the adapter baseline;
  - whose saved test VLAN is not the target's. Recovery looks only at the target's: check both;
  - with a row that names no subtask or step, or a step this group leaves out.

### The vmedia arm

The vmedia arm verifies the media-repository, optical-media and mapping
operations (#1347). A VIOS holds one media repository, and the arm works in it
whoever created it, removing only what this run created. Its subtasks run in three groups:

| Group | Needs | Exits 1 also when |
|---|---|---|
| `vmedia-core` | one repository, the ISO, an unprotected test partition | a step is skipped |
| `vmedia-repository` | a VIOS without a repository | a step is skipped |
| `vmedia-boot` | as `vmedia-core` | the test partition was not powered on |

A default or `all` run still dispatches subtasks 16 to 22 in order. Only `vmedia-core` can qualify a
release.

The former `vmedia` group and the bare `scripts/live_vmedia.py` command are gone:

| To do what `vmedia` did | Run |
|---|---|
| create, replace and delete a repository | `scripts/live_vmedia.py --repository` |
| upload the ISO and round-trip a blank medium | `scripts/live_vmedia.py --core` |
| boot from the ISO and list the mappings | `scripts/live_vmedia.py --boot` |
| clean up after an old `test-results-vmedia.json` | recovery, then subtask 22 on that file, in the order given below for an interrupted run |

- **Targets.** Subtask 16 confirms the VIOS and the test partition on the configured
  system before any write (#2525). With more than one VIOS, the volume group named by
  `LIVE_TEST_VDISK_VOLUME_GROUP_NAME` chooses the VIOS: exactly one may list it, and every
  VIOS's groups must be readable. This holds even when the media repository is in another
  group of that VIOS. If a target is missing, unreadable, ambiguous or not the one a saved
  file recorded, a `vmedia targets` FAIL row says why and subtasks 17–20 write nothing. For
  a different recorded target, run recovery on the earlier run's file, or its copy if a
  rerun replaced it; when it is clean, move aside the files the row names. For a test partition,
  first do the check by hand that the next item gives. Recovery always
  exits 2 for a file that names no VIOS. If that file names media, look for them on every
  VIOS by hand; if a first run was refused, nothing was written.
- **Recorded targets.** Subtasks 0 and 1 record the VIOS by the same rule in every arm, and read
  the test partition on the configured system (#2532). When no single VIOS follows, they
  record none: the note of `hmc_list_vios (baseline)` or the row `recorded VIOS` says why, and
  the steps that need a VIOS are skipped or fail. Subtask 0 also replaces what a saved file
  recorded. If that file names something left, and the VIOS or partition found is another one or
  none, also after a failed read, the run stops with exit 1 before any change and writes no
  results file. Its message names what is left and where. Run recovery on the file of the run
  that made it: a CLEAN result for a file that only copied the record proves nothing.
  Recovery looks the test partition up by its name. When that name now belongs to another partition,
  check the one with the recorded UUID by hand, whatever recovery reports: its state
  (`hmcpctl lpars state <UUID>`), its pending boot order
  (`hmcpctl lpars read-boot-order <system> <UUID>`) and media of the run that are mapped to it.
- **Repository.** Subtask 16 reads every volume group for the repository. When
  none holds one, it creates one in `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`, and
  subtasks 17 and 22 delete it again. It reads that group once more right before the create, and
  creates nothing when that read fails or shows a repository. In `vmedia-core` and `vmedia-boot` it only reads. The
  repository is the run's only when its own create returned PASS. Do not let anything else create
  a repository on the VIOS during the run: the HMC client reports success, and writes nothing, for
  an empty one of the same size made between that read and the create, and the run would then
  delete it. This arm never resizes or deletes an existing
  repository; its create and delete are then gaps that need a VIOS with none. Only the
  vdisk-resize arm grows a repository, and only when its operator setting authorizes it.
- **Protected test partition.** When `LIVE_TEST_PROTECTED_LPAR_NAMES` lists the
  test partition, subtasks 19 and 20 SKIP before any HMC call, naming the gap; the
  reads and teardown still run.
- **Blank medium (subtask 19).** The test partition must read `Not Activated`
  and the repository must have 1 GiB free. The arm reads its baselines (the
  repository's media and size, every storage mapping on the VIOS, and the vSCSI
  adapter rows of the VIOS and the test partition), creates
  `hmcpctl_live_<8 hex>`, mounts it to the test partition (the HMC adds a vSCSI
  adapter pair), tries to delete it while mounted (expected refused), unmounts
  and deletes it, and compares each read with its baseline. The HMC media-name
  pattern admits no hyphen, hence the underscores.
- **ISO (subtasks 18 and 20).** Only when the file at `LIVE_TEST_ISO_PATH`
  exists; the arm never fetches media. It uploads it as
  `<LIVE_TEST_ISO_MEDIA_NAME stem>_<8 hex><suffix>`, checks a same-name upload is
  refused, deletes it, then uploads it again to boot the test partition from it
  and powers the partition off again. The partition ends off, also when it was running
  before. Without the file, both subtasks SKIP and the partition is never powered on.
- **Mappings (subtask 21)** are read on the VIOS and for the test partition.

An adapter or mapping that differs from its baseline after the mount or the
unmount, or an unmount the arm cannot confirm, is a FAIL row marked
`MANUAL RECOVERY REQUIRED` with the command that clears it. The arm never
removes an adapter. Subtask 22 unmounts any medium of this run's that is left from the
test partition, deletes it once no mapping names it, and removes nothing else. A medium
mapped to another partition stays, with a FAIL row.

**The release route, `vmedia-core` (#2526).** Subtask 16 only reads. It stops with a
`vmedia targets` FAIL row when the ISO is missing, the test partition is protected, a target is
not confirmed, or the VIOS does not hold exactly one readable repository; then nothing is
written. Subtask 22 acts only on a medium that a failed step left. The run starts without any
saved record and exits 1 for a skipped step.

After a failed or interrupted core run, do not use subtask 22 on its file: the runner refuses that
name, and a new core run would not know the medium. Work on the same unchanged file:

1. Run `scripts/live_test_recovery.py --results test-results-vmedia-core.json`.
2. For each STRANDED line, check who made what it names, then run its command. Unmount before you
   delete. For a NOT READ line that says the file is damaged, look for the media by hand.
3. Run recovery again. Require a report without a STRANDED or NOT READ line, and exit 0 unless
   the run was interrupted. Two files keep a NOT READ line, so record what you checked instead:
   a file still called damaged after your look by hand found no medium of the run, and the file
   of a run refused before its VIOS was confirmed, which wrote nothing.
4. Only then move the file and its `-observations.json` file aside, and keep them.

After an interrupted or failed `vmedia-repository`, `vmedia-boot` or older `vmedia` run, do not
rerun the group first. Work in this order, with recovery's findings acted on each time:

```bash
uv run --no-sync python scripts/live_test_recovery.py --results <file>
cp <file> <copy outside the checkout>
uv run --no-sync python scripts/live_test_runner.py 22 --results-file <file>
uv run --no-sync python scripts/live_test_recovery.py --results <file>
```

Keep the copy as the run's record. Subtask 22 rewrites `<file>` without the earlier rows, such
as a power-on, so `<file>` then records only the cleanup, and a CLEAN result for it does not
replace the first result.

After an interrupted or failed boot test, the last recovery can report NOT READ because `<file>`
records a boot order write and no baseline. Read the partition's pending boot string with
`hmcpctl lpars read-boot-order <system> <partition>` and compare its devices with
`vmedia_orig_boot_order` in the copy. When they agree, record that and accept the line. The boot test
does not start while its own file holds a boot order that is not restored.

Subtask 22 writes the boot order that `<file>` saved, also over a newer one. So before you run it,
compare `vmedia_orig_boot_order` in `<file>` with the partition's pending boot string. To keep a newer
order, do not run subtask 22 on `<file>`. Act on recovery's other findings with their commands. A run
that restores another run's file never writes that file's boot order. It prints which file holds one.
A file saved before #2560 can hold an order that its run copied from another file.

**A repository that may be the run's.** A create that failed, lost its reply or was interrupted
may still have made a repository, and a delete that was interrupted may have left one. So may one
that did not pass or whose confirming read failed. After such a delete only a read that shows the
repository gives the run its claim back, and a read that shows none settles it. Otherwise the run claims
nothing, deletes nothing and records the volume group. Its `MANUAL RECOVERY REQUIRED` row and
recovery's `media repository unconfirmed` name that group and the command that lists its media. The same happens when a run restores an
earlier file that claims a repository, because subtask 16 did not create it in this run. An older
file's claim is treated in this way too, so subtask 22 no longer deletes on it. Do this by hand:

1. List the media with `hmcpctl storage list-optical-media <VIOS> --vg <group> --system <system>`,
   and find out who made the repository before anything is deleted. The rows in the copy of the file
   do not prove it. A create row that passed with no passed delete row after it means that the run
   made one and may have stopped while it deleted it, or could not read what a failed delete left.
   Subtask 17 also creates again after a passed delete, and a create that failed or was interrupted
   can have made one. In each case the repository that is there now can also be a later one. If no
   run made it, keep it and go to step 3.
2. If a run made it, delete each medium of the run with
   `hmcpctl storage delete-media <VIOS> --vg <group> --name <medium> --system <system>`, and then the
   repository with `hmcpctl storage delete-media-repo <VIOS> --vg <group> --system <system>`.
3. After subtask 22 and the last recovery check of the order above, move aside every saved file
   that names the group: the run's own, `test-results-vmedia.json` and `test-results-round2.json`. The runner
   restores the first of them that exists.

### The vmedia-media-change arm

This arm captures how the HMC and VIOS change the medium in an existing virtual
optical device (#1284), and proves the #1285 load and unload tools. It is not in `all`, and subtask 71
SKIPs outside its own group. ST16 resolves the VIOS, the test partition and the
repository as the vmedia arm does; ST22 removes any medium ST71 left. ST71 needs the
test partition unprotected and `Not Activated` and 2 GiB free in the repository. The
partition's profile must have been applied once: on one never applied the mount is refused
with HTTP 500 REST0269 and leaves a VIOS server adapter behind. The 2026-11-02 answers are
in `tests/fixtures/live/README.md`. It:

- creates two blank media `hmcpctl_live_<8 hex>` and mounts the first to the test
  partition, reading the device (VTD) name the HMC chose;
- runs `help loadopt`, `help unloadopt` and `lsvopt` on the VIOS through `viosvrcmd`;
- Q4: posts the VIOS `ViosSCSIMapping` group with a second mapping naming that VTD
  (expected HTTP 500), then compares the adapter listings with the post-mount ones;
- Q1: posts the group with that mapping's `Storage` naming the second medium;
- Q2: unloads and loads the device through `hmc_unload_optical_media` and
  `hmc_load_optical_media` (#1285), then loads the second medium into the occupied
  device through the tool and as a raw `loadopt`, to capture how a refusal is answered;
- Q3: powers the test partition on, then immediately off, and unloads (with `release`
  only when the plain unload fails), loads with `release`, unloads with `release` and
  loads again, all through the tools;
- Q5 (#1844): with the first medium still mapped, powers the test partition on and unmounts
  it through `hmc_unmount_optical_media` while it runs; when that is refused, powers it off
  immediately and unmounts again. The partition has no operating system, so Q5 shows how the
  HMC answers a running client whose firmware holds the device, never a guest's reservation;
- after each tool step reads `lsvopt` and records a `<step> check` row, PASS only when the
  tool succeeded and the device holds the expected medium or `No Media`. These rows are
  evidence for the reviewer of the run; like every ST71 row they promote no maturity, so
  `media.load` and `media.unload` stay unevidenced in the capability ledger;
- unmounts and deletes its media, reloading an empty device first so the unmount
  can name it, and compares mappings and adapters with its baseline.

An adapter the refused create added (Q4), on the VIOS or the test partition or a
pair of both, is never removed by the arm: each gets a `MANUAL RECOVERY REQUIRED`
row naming its own `chhwres -r virtualio --rsubtype scsi -o r` and slot, and
recovery's unmapped-adapter class reports the VIOS side. A device of ST71's the
cleanup cannot reload is a row and a recovery finding naming `rmvdev -vtd <name>`;
recovery reports only the device names ST71 recorded, never another empty device.

Every HMC call ST71 makes is recorded to
`hmc-captures/vmedia-media-change-<8 hex>.capture.jsonl`, the path its `capture` row
names. That file and `test-results-vmedia-media-change.json` hold lab names: after
recovery and `scripts/live_test_evidence.py test-results-vmedia-media-change.json`,
move both to a private directory outside every repository
(`~/hmc-live-evidence/<date>-<profile>/`). Tokenize the capture there, passing every
system, VIOS and partition name and the HMC host prefix as `--private`:

```sh
uv run --no-sync python scripts/live_capture_export.py tokenize \
  ~/hmc-live-evidence/<date>-<profile>/vmedia-media-change-*.capture.jsonl \
  --out ~/hmc-live-evidence/<date>-<profile>/corpus.json --private '<lab-pattern>'
```

Fixtures taken from that corpus follow `tests/fixtures/live/README.md`, and
`rg -n -e '<lab-pattern>' tests/fixtures/live/` must print nothing before commit.

### The storage arm

The storage arm verifies the volume-group, virtual-disk, mapping and cluster
reads and the disk lifecycle (#1348). Subtask 0 resolves the VIOS and the test
partition as described under *Recorded targets* of the virtual media arm. Subtask 3 reads the inventory before the disk and scratch group cycles.

`storage-core` and `storage-attach` run subtasks 0 and 3 and one disk cycle of subtask 40, without
subtask 42 (#2603):

| Arm | Disk cycles in subtask 40 | Release |
|---|---|---|
| `storage-core` | Lifecycle, then the last comparison | the plan's `storage` arm |
| `storage-attach` | Attach | cannot qualify |
| `storage` | Lifecycle, then Attach | cannot qualify |

`storage-attach` needs the same preparation as the others: preflight with `--group storage-attach`,
the inactive client, and recovery on `test-results-storage-attach.json` afterwards.

- **Inventory (subtask 3).** The volume-group listing is compared with the VIOS's
  own `lsvg`. Clusters and shared storage pools are promoted only when the HMC
  lists some; an empty feed stays a plain row. An absent pool UUID must come back
  empty or not found, and a listed pool is read back.
- **Preconditions (subtask 40).** The test partition must not be in
  `LIVE_TEST_PROTECTED_LPAR_NAMES`. Use plain names (letters, digits, underscores,
  periods or hyphens) for the system, partition and volume group. The group in
  `LIVE_TEST_VDISK_VOLUME_GROUP_NAME` must have 1 GiB free. Before each disk
  creation, including attach, a fresh filtered `lssyscfg` read must return one
  row matching the configured name and this run’s subtask 0 UUID with `Not Activated`
  and `resource_config=1`. A failed or uncertain check skips the cycle and
  stops subtask 40. The runner does not apply a profile.
- **Before each cycle.** ST40 reads the group's free space, its logical volumes through
  `viosvrcmd … -c 'lsvg -lv <group>'`, every storage mapping on the VIOS, and the vSCSI adapter
  rows of the VIOS and the test partition. A second, private read of every mapping must match the
  mapping list and the adapters. An incomplete reply or a mismatch skips the cycle. So does a
  mapping open to any client, anywhere on the VIOS: its owner must change it before ST40 can run.
  The new disk name must be unused in the group and in every mapping, and it is saved in the
  results file before the request.
- **Lifecycle.** ST40 creates a 1 GiB volume `hpctl<8 hex>` and maps it to the test partition (the
  HMC adds a vSCSI adapter pair). A delete while it is mapped is expected to be refused. It then
  detaches the mapping, checks the volume survived, deletes it, and compares each read with its
  baseline.
- **Last comparison (`storage-core` only).** When every result of the lifecycle held, ST40 reads
  the volumes, mappings, adapters and free space again and compares them with the baseline. A
  difference records a `MANUAL RECOVERY REQUIRED` row and saves the disk name again. It then repeats
  the client read; a changed client is a SKIP row. Both fail the run.
- **Attach.** In `storage`, only when every result of the lifecycle held and the baseline is
  unchanged. In `storage-attach` it is the only cycle. ST40 does the same
  through `hmc_attach_disk_to_lpar`, then detach and delete. The reply must show that the disk was
  created, and the listings must show the disk, mapped only to the test partition. If the reply
  shows that only the map failed and no mapping is listed, ST40 still deletes the disk and the
  result stays failed.

**When ST40 stops.** ST40 sends its next write only while every result so far shows that the disk
is the one this run created. Otherwise it records a FAIL row marked `MANUAL RECOVERY REQUIRED`,
keeps the saved name and sends nothing more. The row says what to inspect; it never gives a command
that changes anything. ST40 never removes an adapter. Apart from the one guarded delete it expects
to be refused, it deletes the volume only after a listing shows no mapping backed by it.

A failed run does not always keep the name. Both cycles clear it when the last delete reports a
failure but every read is back at the baseline. The first cycle also clears it in these cases:

- The create is refused and nothing changed.
- An adapter is left over. ST40 reports it in a `MANUAL RECOVERY REQUIRED` row and still deletes the
  disk. The attach cycle keeps the name in this case.
- The free space is not back at the baseline after the last delete. The attach cycle keeps the name
  in this case too.

No name then blocks a rerun, and a rerun overwrites the results file. Run
[recovery](#4-confirm-the-system-is-clean) and keep a copy of the file first.

**Finishing with a saved name.** While `artifacts.storage_disk_name` in the results file a run
restores is set, ST40 skips before any request. A clean recovery does not clear the name. To finish:

1. Run [recovery](#4-confirm-the-system-is-clean) on the results file that holds the name. If it cannot read the file,
   keep the file and inspect by hand.
2. Look for the name in the volume group and the mappings, and for adapters toward the test
   partition with no mapping. Recovery reads only the VIOS that run selected, so check every VIOS
   of the system. A rerun may select another VIOS, and it overwrites the results file with the
   earlier `MANUAL RECOVERY REQUIRED` row.
3. Verify who created what remains before you change anything, then resolve it.
4. Move aside every saved results file that holds the name. A `storage` run restores the first of
   `test-results-storage.json`, `test-results-vmedia.json` and `test-results-round2.json` that
   exists.

`storage-core` and `storage-attach` restore no name from any file. Each only refuses to start while
its own earlier results or observations file exists, so resolve a saved name before you move that
file or start either arm.

**Scratch volume group (subtask 42, #1370).** In a full storage run, this step
requires verified passes for create, map, detach, delete and attach. A failed
or skipped subtask 40 call or a pending disk blocks it even if a later read
looks clean. Run recovery even after this skip. It checks for disks, mappings
and server adapters independently. Conflicting group activity or reservation
evidence leaves recovery unresolved. Separate subtask 42 and volume-group runs
retain their own guards.

The scratch group step is disabled unless both
optional `.env` settings are supplied: `LIVE_TEST_SCRATCH_PV_NAME=hdisk<n>` and
`LIVE_TEST_SCRATCH_VG_NAME=hpvg<8 lowercase hex>`. Use the one physical volume
explicitly released by the operator and an absent group name for this authorized
run. Preflight discloses these exact names; it saves no state. Never choose a disk
from inventory automatically or reuse an existing group.

Before create, the arm compares REST group names with VIOS `lsvg` and captures
`lspv -field pvname pvid vgname -fmt :`,
`lspv -free -field pvname pvid size -fmt :`, and `lsvg`. A successful free-listing
literal `":"` also means an empty free inventory. The explicit disk must appear free, in no
group, with the same identified PVID in both listings. The arm
records its pending group before one `hmc_create_volume_group` call and reads
back through REST and VIOS even after a refused or lost create response. It never
retries create (ADR 0136).

Cleanup uses `viosvrcmd -m <system> --id <VIOS id> -c 'reducevg <run-group> <explicit-PV>'`
only after `lsvg -pv <run-group> -field pvname -fmt :` proves exact single-PV
membership, `lsvg -lv <run-group>` proves no logical volumes, and the complete
PV inventory differs only by that disk's new group with its original PVID.
There is no force flag, root command, metadata repair or product delete-group API.
Plain `reducevg` removes the group when its last PV is removed. A passing command
is insufficient: REST/VIOS absence and exact before/after snapshots must match.

Unreadable state, unsafe membership, refused cleanup or snapshot drift fails with
`MANUAL RECOVERY REQUIRED` and retains the pending artifact. Recovery reports a
run-owned scratch group or unresolved restoration even when REST lists no group;
every invocation validates and restores its existing results before client setup.
Only selected runs borrow other-arm fallback context; rejected reports stay unchanged.
Compare durable run results and private before/after snapshots with independent reads before any
manual removal. Do not retry create or repair metadata automatically. Run recovery
after every attempt. A second create requires a separate operator allowance.

### The vios-backup arm

The vios-backup arm verifies the VIOS backup catalog, a `viosioconfig` backup
and its restore (#1349) on the VIOS serving `LIVE_TEST_LPAR_NAME`. It runs only
when dispatched as its own group; `all` and a bare run skip it.

Before it, an operator confirms with read-only commands where that VIOS's
management IP address sits relative to its Shared Ethernet Adapter, and rules on
whether to go ahead when it is on the SEA. The arm records the interfaces but
does not gate on them. Because a restore can rewrite that SEA, the way back is
the HMC console, so the arm guards on it instead.

- **Preconditions.** The test partition is `Not Activated`, it is the only
  non-VIOS partition on the system, and exactly one VIOS holds exactly one disk
  mapping toward it. That VIOS's RMC state reads `active`, and it has a virtual
  serial server adapter the HMC can open a console on. Otherwise the arm SKIPs
  and changes nothing.
- **What it changes.** It backs up the VIOS's I/O configuration to
  `hmcpctl-live-st37-<8 hex>`, removes the test partition's disk VTD (the backing
  logical volume stays), and restores the backup with `-r`, which lets the HMC
  restart the VIOS. Run it with `HMC_SSH_TIMEOUT=2400` exported: the restart
  happens inside one `rstviosbk` call. Preflight refuses a lower value.
- **What it checks.** The disk mapping is back on the same server adapter with
  the same backing device; the VIOS's mapping list and its `lsmap -all`,
  `lsmap -all -net`, `lsmap -all -npiv` and `lsdev -virtual` listings equal the
  baseline, line order aside. If the mapping is not back, it recreates it with
  `mkvdev` and records the restore as failed.
- **Cleanup.** hmcpctl has no backup-removal tool (#698). The arm removes its
  backup through `hmc_run_command` only when a final read equals the baseline:
  the REST mapping set, the four listings, and the VIOS's own
  `lsmap -vadapter`. After the restore it waits, up to 2400 s, for RMC to read
  `active` and the VIOS to answer `ioslevel`. When that never happens, the
  restore call ended without an exit status from the HMC (a timeout or a dropped
  session), or a read failed after a change, it recreates nothing and changes
  nothing more. In those cases, and whenever the final read is off the baseline,
  it keeps the backup: it is the way back. The recovery check then reports
  `VIOS off baseline, backup kept` (exit 1), never the backup's bare removal. Recover the VIOS
  through its HMC console first, then remove the backup by hand, as the recovery
  check prints:

  ```sh
  rmviosbk -t viosioconfig -m <system> -p <vios> -f hmcpctl-live-st37-<8 hex>.tar.gz
  ```

  Use the name `lsviosbk` lists: the HMC catalogs a backup made with
  `-f <name>` as `<name>.tar.gz`, and `rstviosbk` and `rmviosbk` refuse the bare
  name with `HSCLC455`.

  and recreate a missing mapping with
  `viosvrcmd -m <system> -p <vios> -c "mkvdev -vdev <backing> -vadapter <vhostN> -dev <vtd>"`.
  The names are in the results document's `artifacts.vios_backup_*` fields.

### The pcm arm

The pcm arm verifies `hmc_set_pcm_preferences` (#634). Subtask 38 changes the
managed system's PCM collection preferences, which every PCM consumer of that
system shares. It reads the five flags (`LongTermMonitorEnabled`,
`AggregationEnabled`, `ShortTermMonitorEnabled`, `ComputeLTMEnabled`,
`EnergyMonitorEnabled`) and records that read as the row
`hmc_get_pcm_preferences (snapshot)` before its first write. Then, for each flag,
it sets the opposite value, reads it back, and writes all five snapshot values
again: the HMC couples the flags, and enabling aggregation also enables
long-term monitoring and, where the system supports it, energy monitoring. It
reads the flags back after each restore. If the snapshot has aggregation off and
long-term or energy monitoring still reads on instead of its saved off value,
it makes one ordered restore attempt: turn aggregation off, read it back off,
then write all five saved flags and require an exact snapshot readback. A failed
read, refused restore write, or remaining mismatch stops further toggles and
requires manual recovery. It passes only when every restore succeeds and a final
read equals the snapshot. While
aggregation is on, the HMC holds long-term monitoring on, and energy monitoring on
when the system is capable, so the arm expects the HMC to accept those two
toggles and read them back unchanged. Any other flag that does not read back flipped fails its assertion.

Before the run, save a read of the flags outside the repository. A hang-up writes
no results document at all:

```sh
uv run --no-sync hmcpctl metrics prefs ManagedSystem <system> > ~/pcm-before.json
```

If the run fails or stops partway, restore the five values from that read, or
from the snapshot row in `test-results-pcm.json`, choosing each flag's on or off
form:

```sh
uv run --no-sync hmcpctl metrics set-prefs ManagedSystem <system> \
  --ltm|--no-ltm --aggregation|--no-aggregation --stm|--no-stm \
  --compute-ltm|--no-compute-ltm --energy|--no-energy --yes
```

If long-term or energy monitoring still reads back on after that restore while the
saved read has aggregation off, turn aggregation off first
(`hmcpctl metrics set-prefs ManagedSystem <system> --no-aggregation --yes`) and run the
five-flag restore again: aggregation holds both on.

Do not run the arm again until a fresh read matches the saved one. The next run
overwrites `test-results-pcm.json` and takes the flags as it finds them as its
snapshot.

### The lpar-config arm

The standalone lpar-config arm verifies configuration, DLPAR and boot order
on one scratch partition it creates and deletes (#1345). Calling the named
wrapper with no arguments always selects this diagnostic, even with a guest
fixture configured. The release route below also uses a separate running guest.

- **Before.** It reads the system's partition names, free processing units and
  free memory (with the memory region size). It creates nothing while a
  partition named `hmcpctl-live-lpar-*` exists: that prefix is reserved for this
  arm, so run the recovery check first.
- **The partition.** `hmcpctl-live-lpar-<8 hex>`, ownership-stamped with caller
  token `lparcfg-<8 hex>` (the same hex): 1024/2048/4096 MiB, shared uncapped,
  0.1/0.5/1.0 processing units, 1/1/2 virtual processors.
- **Dedicated assignment (optional).** Existing `LIVE_TEST_DEDICATED_PCIE_*`
  settings must select this same system. Before creation, the arm reads the exact
  admitted release/model, all profile `io_slots` and dedicated inventory. It
  requires an unowned slot listed by no profile. An explicit DRC selects only
  that slot; otherwise it selects the first eligible slot. On the run's empty
  scratch profile it calls `hmc_modify_lpar` with `assignments.dedicated`, judges
  the completed delegate step and exact profile readback, then restores the
  profile before any SMS activation. It compares every other profile and the
  final all-profile/slot baseline. Failed or malformed reads remain FAIL;
  missing settings, no eligible slot or a valid unsupported environment are SKIP.
  The unimplemented SR-IOV and vNIC writes produce prerequisite diagnostics.
- **While Not Activated.** One `hmc_modify_lpar` (desired and maximum memory and
  desired units), then small, large, no-op and empty `hmc_dlpar_mem` and
  `hmc_dlpar_proc` requests, and one memory request above the maximum whose
  answer is recorded but never observed. It renames the partition to
  `<name>-rn` and back, sets a two-path pending boot order, and calls
  `hmc_clear_lpar_boot_order`, which must refuse (#1048).
- **Activated.** It activates the partition to SMS and makes one small memory and
  one small processor DLPAR request. These rows are never observations. The
  partition has no operating system, so it has no RMC connection: on V10R3 the HMC
  refused both with `HSCL7016` (the partition must be running), and the arm records
  each as a SKIP naming that gap; any other failure there stays a FAIL. The
  activation used the partition profile, which discarded the configuration changes
  made while it was Not Activated (#1170). DLPAR on a running operating system is
  therefore unverified. The resource observation covers only the resource path;
  the optional dedicated case emits its own observation after cleanup.
- **After.** It powers the partition off, deletes it by UUID only while its
  description still carries the run's caller token, and compares the system
  reads with the ones taken before (one re-read after 30 s on a difference).
  Observations are recorded with `cleanup` `passed` only when the delete is
  confirmed and the compare holds.

An uncertain dedicated restoration prevents subsequent cases, activation and
normal deletion. Recovery remains read-only: inspect the saved baseline, scratch
profile `io_slots` and dedicated ownership before removing the retained partition.
A teardown that cannot confirm the delete records a FAIL row marked
`MANUAL RECOVERY REQUIRED`. Check the partition's description for the caller
token, then run
`chsysstate -m <system> -r lpar -n <name> -o shutdown --immed` (when it is not
Not Activated) and `rmsyscfg -r lpar -m <system> -n <name>`.

#### Running guest release verification

Use the authorized release window for this route. The operator provisions a
disposable, normally owned and unprotected AIX/Linux guest on the same system.
It must be running with active RMC, both dynamic capabilities, dedicated memory,
shared processors, Disabled or Suspended profile sync and no pending changes or
operations. Keep exclusive control through recovery. Use a distinct guest from
every other fixture, including the profile target, netboot guest and scratch.
Do not reuse a reserved scratch prefix. Ensure enough free memory and CPU,
guest headroom and virtual processors. Leave the guest running throughout.

Set the REST port explicitly, including for 443, to exclude implicit fallback.
In the supplementary file set `LIVE_TEST_DLPAR_FIXTURE` to the absolute physical
path of a mode-0600 `fixture.json` in a fresh operator-owned mode-0700 directory
outside Git. No links or other files. Use a different directory from ST77 and
the window outputs. Supply exactly these JSON fields.

| Fields | Required values |
| --- | --- |
| `commit`, `tree` | Full lowercase Git hashes of the clean deployed candidate and its tree |
| `host`, `system_name`, `system_uuid` | Exact HMC host, configured managed system name and lowercase UUID |
| `name`, `uuid`, `partition_id` | Exact guest name, lowercase UUID and positive integer ID |
| `exclusive`, `disposable`, `max_writes` | Two literal booleans `true` and integer `4` |
| `original_mib`, `target_mib` | Integer MiB, region aligned, target exactly one region higher |
| `original_units`, `target_units` | Two-place decimal strings, for example `"2.00"` and `"2.10"`, exactly 0.10 apart |

Check the dry-run mutation boundary against the actual destination, account,
agent, trust settings, guest and values before authorization. The window passes
the approved digest via `--dlpar-sha256` to hardware preflight, the named arm
and read-only recovery. Preflight writes `preflight.json`. The arm exclusively
reserves `results.json` beside it via `--results-file`. No configuration-only
preflight can authorize dispatch.

For this route ST39 creates scratch with one REST request. It requires the
requested name and a distinct UUID in both the reply and a fresh scoped read
before stamping ownership. Uncertain identity or ownership leaves the scratch
intent for manual inspection. ST39 runs the inactive resource changes, no-op
and refusal checks, and pending boot order checks described above. It deletes
the confirmed scratch partition without power actions. Only the standalone
diagnostic selects a dedicated slot or renames scratch. The release route
requires no spare slot, even when dedicated settings are present.
Only after cleanup and baseline comparison does it increase and restore memory,
then increase and restore shared processor units. It journals each intent
durably before transport. The response must already agree with the intended
resource values. A delayed or contradictory reply stops the sequence even if a
later read agrees. Each step requires fresh agreement between partition
state and independent CLI runtime reads. Guest REST reads must report shared
configured, current and runtime processor modes and matching current and runtime
entitlement. Guest reads and write responses must preserve the original
capping mode, shared pool ID and uncapped weight, including agreement across
configured, current and runtime fields where applicable. A profile-scope
warning is expected with sync disabled. The settings must still agree at each step.

For detail reads and Advanced reads or write replies, ST39 accepts two
explicit Atom `SELF` links in either order. Both must use the configured origin
and match the request, with no query for detail and exactly `?group=Advanced`
for Advanced. One path must be `/rest/api/uom/LogicalPartition/{P}` and the
other `/rest/api/uom/LogicalPartition/{P}/{P}`. Each `P` must match the selected
guest UUID ignoring case. The repeated path is invalid alone. The MCP reply
must retain the exact link selected from the verified POST pair.

A single partition link or a pair may also have one empty Atom link with only
`rel="MANAGEMENT_CONSOLE"` and an absolute HTTPS href on the same origin to
`/rest/api/uom/ManagementConsole/{C}`. Here `C` is a console UUID. The link
must have no query or fragment and cannot identify the guest.

For a configured and current `capped` guest with no REST uncapped weights,
ST39 also accepts the literal runtime sharing value `Unknown` with independent
corroboration. The private policy records `runtime_mode` as `Unknown`.
Changing between that value and explicit `capped` stops the attempt.
A bounded, partition-filtered `lshwres -r proc` read must return one matching
ID and name with shared current and pending processors, both sharing modes
`cap`, matching pools, zero current, pending and runtime uncapped weights,
and matching processor counts and processing units. ST39 checks this at
preflight, before scratch, before, during and after each guest edit and
during recovery. Missing or inconsistent evidence stops the run. This
projection cannot establish an explicit runtime sharing mode. Independent
runtime entitlement and restoration checks still apply.

If interrupted, preserve the entire private directory, including any
`results-observations.json` sidecar. Inspect the last guest intent, readback
and original baseline. Stop writes on any uncertainty. If the window did not
run recovery, use the exact approved digest and absolute results path once.

```sh
uv run --no-sync python scripts/live_test_recovery.py --results "$private_results" --dlpar-sha256 "$approved_digest"
```

Recovery independently checks scratch absence and guest and system restoration.
It reserves `recovery.json` before reading hardware. A failed first check
permanently holds this attempt. Later reads are diagnostic only. Reconcile
manually under separate authorization. Never replay a write or power the guest
to recover. Preserve every record privately and use a new directory and fresh
authorization for any later attempt. Only the filtered projection can be shared.

### The lpar-power arm

The lpar-power arm verifies the LPAR power and lifecycle operations (#1346) in two
routes. Each has its own results file, recovery and evidence.

- `lpar-power-core` is the release check. It creates, powers and deletes partition A,
  and it changes no disk, VIOS object, slot or saved profile.
- `lpar-power` is an integration test. It provisions and decommissions partition P with
  one VIOS logical volume, and with a spare dedicated slot when one is configured.

Neither changes another partition, volume or mapping: every mutating call
names the run's partition (by UUID once it has one), its volume, or a mapping
backed by it. Both SKIP unless `HMC_AUTHORIZE_POWER_OPERATIONS=true`, so their power
evidence covers the ownership-guarded path, as bare-cec's does. Results saved before the
split hold both partitions in one `lpar-power` file, and recovery still reads them.

- **Before.** Both routes read partition names and states, free processing units and
  memory, and I/O slot owners. The integration test also reads, on the one VIOS holding
  `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`, its storage mappings, its vSCSI server
  adapters and the group's volume names. Neither route creates anything while a
  `hmcpctl-live-pwr-*` partition exists, nor the integration test while an `lppwr*`
  volume does: both prefixes are reserved for this arm.
- **Partition A**, `lpar-power-core` only (`hmcpctl-live-pwr-<8 hex>`, caller token `lparpwr-<8 hex>`,
  the lpar-config arm's resources). Two creates hmcpctl refuses after its own
  reads and before any HMC write (processing units above the virtual processors;
  memory above the system's configurable memory; a create the guard lets through
  is a FAIL and is removed by the teardown's prefix sweep) and a duplicate-name
  create, then: activation to
  SMS through the partition profile, a second PowerOn while activated (it must
  report `already_activated` and submit nothing), a delete while activated (refused),
  a 30 s console capture, a delayed power-off, activation of the current
  configuration to Open Firmware with an explicit operation type and keylock, an
  immediate power-off, `hmc_power_lpar` start, immediate restart, immediate stop,
  a repeated stop (already in state) and a replayed request id, and the delete.
- **Partition P**, `lpar-power` only (`…-p`). Only when exactly one VIOS lists the configured group
  with 1 GiB free and `LIVE_TEST_PROVISION_VLAN_ID` has a virtual network. The
  provision needs `LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW=true` and is skipped
  without it. With the dedicated arm's `LIVE_TEST_DEDICATED_PCIE_*` keys naming the run's
  system, it picks the configured slot, or else the first slot no partition owns and no
  profile lists, and sends it as a `default_profile` dedicated assignment; otherwise it
  records a gap SKIP and sends none. It then creates the 1 GiB
  volume `lppwr<8 hex>` through provision's `storage.capacity_mib` and provisions P on it (virtual Ethernet on the VLAN, vSCSI
  mapping, saved profile, the slot, PowerOn). Once P
  is activated, P's default and current profile must both be the `hmcpctl_…` profile
  the operation saved (`saved-profile-activated`; ADR 0313), and the client adapter is
  listed only after that activation, so it proves the adapter survived it. With a slot
  sent, `lshwres` must show P owning it (`pcie-slot-owned`; ADR 0318). It then proves the
  decommission dry run inventories the exact vSCSI
  mapping and client adapters without changing them. The real decommission runs as the
  journaled operation `<token>-p-decommission` (ADR 0320) with
  `storage_cleanup=delete_owned` and `exclusive_writer_window=true` (ADR 0323); a run
  still going after its 600 s wait is polled to terminal or paused and repeated for its
  result. It removes its own mapping before deleting P, then deletes the run volume,
  which provision created and the ledger owns; the arm proves P and its mapping absent,
  the run volume deleted and reported in `storage.deleted` (`owned-disk-deleted`), and
  foreign mappings, the group's other volumes, `lspv` and `lsrep` unchanged
  (`shared-storage-retained`). The arm no longer exercises `retain` natively; the
  2026-10-09 run is its evidence. On 2026-11-03 (V10R3, POWER9) the `delete_owned`
  decommission held all eight of its assertions and recovery reported clean (#1848).
  Teardown deletes the run volume only when a run stopped before the decommission
  removed it.
- **Reported as prerequisite diagnostics without an attempted call.** `hmc_dump_restart_lpar`,
  provision's SR-IOV and vNIC arguments, a graceful `hmc_power_lpar` stop or
  restart, the same on IBM i without RMC (ADR 0372), and whole-system power.
- **After.** Teardown abandons any `hmc_power_lpar`, provision or decommission operation
  left open, each with its own tool. Any failed,
  cancelled, or unproven decommission attempt retains its remaining resources for
  manual recovery; teardown does not retry mapping or partition deletion. When no
  decommission attempt started, teardown detaches a
  run mapping while its partition exists, powers off and deletes each run
  partition only while it carries the run's caller token (the provisioned one is
  kept while its mapping could not be detached), then deletes the volume.
  The before reads are compared (one re-read after 30 s on a difference).
  Observations carry `cleanup` `passed` only when every run object is gone and the
  compare holds. A sequence that stops early (a power step that does not settle)
  still records each operation it entered, failed, with the assertions it never
  reached absent: re-run rather than copy those observations.

The optional `--detach-probe` mode (#1391) selects only a diagnostic comparison:
one ownership-stamped ST41 scratch partition and one run-owned 1024 MiB volume in
`LIVE_TEST_VDISK_VOLUME_GROUP_NAME`. Two previous attach attempts consumed two of
the three-cycle total ceiling. This invocation uses only the remaining cycle:
attach while Not Activated, activate only the owned scratch partition into Open
Firmware, then detach the same mapping ID. It changes no existing test partition
and runs no provision, decommission or dedicated-PCIe path.

After the orchestrator grants the exact pushed head, run:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-power --detach-probe
uv run --no-sync python scripts/live_lpar_power.py --detach-probe
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-power.json
uv run --no-sync python scripts/live_test_evidence.py test-results-lpar-power.json
```

Archive the previous private result file before this invocation; its failed
observations remain failed. The previous Open Firmware attach was refused with
HSCL7006 and did not exercise detach, so it establishes no detach cause.

Private result provenance records `detach_probe: true`. The remaining cycle captures
exact mapping and reciprocal adapter identities, both endpoint state/RMC, and the original
response/HTTP/REST/HSCL evidence. A failed response remains failed even when the
mapping disappeared. Activation requires a successful attach, exact protected
inventory and the owned reciprocal adapter pair. Detach requires the same proofs
after activation and both endpoint state/RMC contexts. Malformed/duplicate inventory,
unrelated adapter drift, failed attachment or uncertain cleanup stops without retries
and retains assets for manual
recovery; the existing ST41 recovery prefixes apply. Run recovery after interruption
too. Raw result JSON stays private; publish only filtered, commit-stamped evidence.
Successful cleanup requires successful responses and independent absence proofs;
a failed cleanup response stops subsequent writes even if its effect is visible.
One remaining cycle may not reproduce an intermittent cause. Product detach success
policy and any ADR 0136 amendment require a separate evidence-based operator decision.

Live on V10R3 (2026-10-07, POWER9) seven of its eight observations passed:
`lpar.create`, `lpar.power_on`, `lpar.capture_console`, `lpar.power_off`,
`lpar.power`, `lpar.delete` and `lpar.decommission`. `provision.lpar` with the
dedicated-slot argument failed and stays failed: the slot is written into the new
partition's profile, but the provision's PowerOn activates the current configuration,
so the running partition does not own the slot (#1390). Provision now activates the
profile it saves (ADR 0313) and writes the slot into that profile first (ADR 0318), and
the arm asserts `pcie-slot-owned` again. On 2026-11-03 (V10R3, POWER9) all eight observations passed, `provision.lpar`
including `pcie-slot-owned`, and the post-run compare showed the slot unowned again.

`lpar.power_on` passed on a re-run after #1392. The first run's current-configuration
activation ended `FAILED_TO_START` with "Parameter 'OperationType' is not allowed for
this Job." (`INVALID_PARAMETER`), and the same request without `operation_type`
reached Open Firmware. The tool now accepts `operation_type="activate"` and sends no
`OperationType`, and the arm's one activation, still stating `activate`, reached Open
Firmware.

`hmc_detach_storage_mapping` also answered `REST0126` carrying `HSCL2957` (no RMC
connection to the VIOS) while the VIOS read `rmc_state` active, and the readback
showed the mapping removed. That historical run used a separate pre-detach; it
does not prove native mapped decommission. Native decommission preserves a
refused detach as an error and stops, even if diagnostic readback suggests an
effect. ST41 now requires the native product path and complete readback proof.

A teardown that cannot finish records a FAIL row marked `MANUAL RECOVERY
REQUIRED` naming the commands: for a partition, `chsysstate … -o shutdown --immed`
and `rmsyscfg`; for a mapping, `rmvdev -vtd <device>` on the VIOS before the volume's
`rmlv`. The arm never removes a VIOS adapter: a server adapter left after the detach
fails the compare.

### The provision-boot arm

The provision-boot arm (subtask 72, #1849, ADR 0326) is the native proof of provision's
installer boot. Each run needs its own operator authorization naming the partition,
the media and the run length: it powers a partition on.

- **Inputs.** The lpar-power arm's: one VIOS listing `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`
  with 1 GiB free, a virtual network on `LIVE_TEST_PROVISION_VLAN_ID`,
  `LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW=true` and
  `HMC_AUTHORIZE_POWER_OPERATIONS`. The VIOS needs one media repository with room for
  the ISO at `LIVE_TEST_ISO_PATH`, which the runner serves as the vmedia arm does and
  adds to `HMC_ISO_URL_ALLOWLIST`.
- **Run.** It provisions one partition `hmcpctl-live-pwr-<8 hex>-p` on a new 1 GiB
  volume `lppwr<8 hex>`, with prepared media described from the ISO's own SHA-256 and
  size, a locally administered MAC and documentation addresses, and `boot: immediate`
  with `wait_seconds` 300. A run still going is repeated until it pauses or ends.
- **Assertions.** `mount-accepted` (no REST0269 on the provision-created partition),
  `saved-profile-optical-slot`, `revalidated-before-power-on`, `installer-powered-on`,
  `activated-from-saved-profile` (`curr_profile` is the saved `hmcpctl_…` profile),
  `optical-adapter-after-activation` (the mount's client slot is in the running
  partition's vSCSI adapters), `optical-mapping-after-activation`, and
  `boot-wait-ended-truthfully` (the run ends `boot_started` on a code in the
  boot-started set, or pauses `needs_attention` with the codes it saw). The observed
  reference codes stay in the private results.
- **After.** It abandons the operation, powers the partition off, unmounts and deletes
  the medium, then runs the lpar-power arm's teardown (detach, delete the partition and
  the volume) and compares the lpar-power baseline.

Its first run below used `wait_seconds` 120 and the assertion
`refcodes-observed-without-boot-started-claim`, from before #1850 filled the code set.

Live on V10R3 (2026-11-03, POWER9, commit `02389897`), all eight assertions passed and
recovery reported CLEAN:
- The mount on the provision-created partition was accepted the first time, with no REST0269.
- The partition ran from the saved `hmcpctl_…` profile with the optical client slot in its
  current configuration and the mapping still listed.

In the boot wait, the twenty newest reference codes all carried one HMC timestamp, so only
the HMC's row order separated them. The run's repository, volume-group and boundary-partition
reads before and after were identical.

### The native boot-started arms

The `native-ubuntu-boot-started` and `native-rocky-boot-started` groups (subtask 72, #1850,
ADR 0328) run the provision-boot arm with one profile's producer-built launcher, so the guest
reaches the distribution's installer. Each window needs its own operator authorization: it
powers a partition on and puts a guest on the network.

- **Inputs.** The provision-boot arm's, plus `LIVE_TEST_NATIVE_BOOT_MAC` and, per profile,
  `LIVE_TEST_NATIVE_<UBUNTU|ROCKY>_ISO_PATH` and `LIVE_TEST_NATIVE_<UBUNTU|ROCKY>_MEDIA_RESULT`.
  The result is the producer's `iso-chain-media-v1` output for an unbound build; the arm
  refuses it unless it names the group's profile and the configured MAC and describes the
  ISO's own SHA-256 and size. The launcher's network comes from that result, so its address
  must be one the operator assigned and whose usual owner stays powered off: the arm SKIPs
  unless `LIVE_TEST_LPAR_NAME` reads Not Activated. The launcher embeds that network, and the
  runner serves it on the specific local address selected by `LIVE_TEST_ISO_BIND_HOST`.
  Hosts that can reach this address can download the launcher during the window.
- **Run.** The partition gets 6,656 MiB, the configured MAC and the producer's network, and
  boots that ISO. After the provision call it reads the VIOS's `os_version`, the HMC's `date`
  between two runner UTC reads, then up to 100 reference codes and the partition state every
  15 s, until 900 s after the first provision call. Every read is kept whole in the private
  results.
- **Assertions.** The provision-boot arm's eight, plus `vios-level-read`, `hmc-clock-read`
  and `refcodes-read-while-running`.
- **After.** The provision-boot arm's teardown and recovery: recovery witnesses it as
  subtask 72.

Live on V10R3 (2026-11-04, POWER9, VIOS 4.1.2.00):
- **Runs:** Ubuntu at commit `e2c31395` (grant #26) and Rocky at `62198c15` (grant #27). The boot
  arm is unchanged between them.
- **Result:** the eleven assertions of those commits held each time, recovery reported CLEAN,
  and the before and after reads were identical. Those commits still had an empty code set, a
  120-second wait and the assertion `refcodes-observed-without-boot-started-claim`.
- **`boot_started` path:** at commits `c34e8b6c` and `00733928` (2026-11-04, #1854), with the
  filled set and a 300-second wait, every run ended `boot_started` on `CA00E105`. All eleven assertions held,
  including `boot-wait-ended-truthfully`; recovery reported CLEAN, and the before and after
  reads were identical.
- **Refcodes:** both runs ended at `CA00E105`, about 130 seconds after power-on, and posted
  nothing after it while Running.
- **Clock:** the refcode clock ran about 1 h 44 min ahead of the HMC's UTC `date`.

ADR 0328 records these findings.

### The logical-workflow arm

The `logical-workflow` arm (subtask 73, #1854) runs the plan, create, reconfigure, hand-off
and destroy workflow on one partition with the registered catalog (ADR 0330). It calls
both core and non-core tools by name (ADR 0454) — `hmc_plan_lpar`,
`hmc_provision_lpar`, `hmc_inventory`, `hmc_reconfigure_lpar`, `hmc_inspect_lpar`,
`hmc_prepare_host_handoff`, `hmc_invoke_tool`, `hmc_power_lpar`, `hmc_decommission_lpar`
and `hmc_operation_status`. Every other tool it calls is an
independent witness read or teardown. It needs its own operator authorization: it powers
a partition on once.

- **Inputs.** The provision part of the lpar-power arm's: one VIOS listing
  `LIVE_TEST_VDISK_VOLUME_GROUP_NAME` with 1 GiB free, a virtual network on
  `LIVE_TEST_PROVISION_VLAN_ID`, `LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW=true` and
  `HMC_AUTHORIZE_POWER_OPERATIONS`. It creates nothing while a `hmcpctl-live-pwr-*`
  partition or `lppwr*` volume exists.
- **Run.** A failed provision, reconfigure or hold release ends the workflow, and a stop
  that does not complete skips the decommission:
  1. Plan `hmcpctl-live-pwr-<8 hex>-p` with exactly provision's inputs; the plan writes
     nothing, and its digest is set exactly when a candidate is selected with no request
     blocker (`plan-outcome-consistent`).
  2. Provision `hmcpctl-live-pwr-<8 hex>-p` with `power_on` false, on a new 1 GiB volume
     `lppwr<8 hex>` and the VLAN: `workflow-completed`, `ownership-stamped`,
     `left-not-activated`, `storage-mapping-listed`, `last-activated-is-default` (provision
     applied its saved profile, ADR 0331) and `adapters-after-apply` (a client network
     adapter on the VLAN and a vSCSI client adapter are still listed).
  3. `hmc_inventory` selected to the system lists the system (`boundary-system-listed`), the
     run's partition by UUID and name (`run-partition-listed`), only partitions of that
     system (`partitions-belong-to-system`) and its capacity, partitions and ownership
     sources as `ok` (`system-sources-read`); the plan's candidates must name that system's
     UUID (`lpar.plan`: `plan-targets-boundary-system`).
  4. Reconfigure `{memory_mib: 3072, processors: 2}`; every change must read back
     `profile` (`inactive-change-classified-profile`).
  5. Inspect with `resources` and `rmc`: the partition reads Not Activated with the new
     desired memory and virtual processors (`reports-the-change-inactive`), and the
     resources section lists a mapping backed by the run volume
     (`reports-the-owned-mapping`).
  6. Hand off (ADR 0193): `hmc_prepare_host_handoff` prepare with `hold` and the label
     `hmcpctl-live-<8 hex>` returns a `hold_id`, the label and a document naming the
     partition (`hold-placed`); the document never carries the `hold_id`
     (`document-withholds-hold-id`); a repeat returns the same hold
     (`repeat-returns-the-hold`). While it is held, `hmc_invoke_tool` dispatches
     `hmc_inspect_lpar`, which must answer for the partition with the new desired memory
     (`tools.invoke`: `dispatches-a-read-as-direct`), and `hmc_power_lpar` start without
     the `hold_id`, which must be refused `partition_held` with the partition still Not
     Activated (`hold-refuses-a-mutation`, and `dispatched-mutation-meets-the-hold` for
     `tools.invoke`). Release with the `hold_id`; a hold-less prepare must then report no
     hold (`release-drops-the-hold`). The HMC is only read in this step.
  7. `hmc_power_lpar` start (`start-completed-activated`); once in firmware,
     `hmc_get_lpar` must show 3072 MiB current memory and 2 allocated virtual
     processors (`started-with-the-change`). Then stop, immediate; the stop's own job and an
     independent state read must both say Not Activated
     (`stop-immediate-completed-not-activated`) before the decommission runs. The partition
     has no installer media or operating system, so it stays in firmware.
  8. The lpar-power arm's decommission cases: a dry run that inventories and changes
     nothing, then `storage_cleanup=delete_owned` with its eight assertions.
- **After.** A hold the run placed and did not release is released, an open reconfigure is
  abandoned with its own tool, then the lpar-power arm's teardown and baseline compare run.
  Recovery reads for it what it reads for subtask 41. Holds are local state, not HMC state,
  so recovery does not read them: when the run records `MANUAL RECOVERY REQUIRED` for the
  hold, run `hmcpctl holds list` on the runner host and `hmcpctl holds release` for the
  run's partition before any other partition work.

Live on V10R3 (2026-11-04, POWER9) at commit `c34e8b6c`, before ADR 0331: provision passed,
and reconfigure ended `failed` in phase `validating` with ADR 0314 Decision 2's refusal. The
partition's last-activated profile was still the creation profile. Recovery reported CLEAN and
the before and after reads were identical. A capture the same day showed that applying the saved
profile without activation sets both `LastActivatedProfile` and `curr_profile` to it and keeps
the adapters and mapping; ADR 0331 records it.

Live on V10R3 (2026-11-04, POWER9) at commit `00733928`, with ADR 0331: 17 rows, all PASS.
Every observation passed with cleanup passed:
- `provision.lpar` 6/6, including `last-activated-is-default` and `adapters-after-apply`;
- `lpar.reconfigure` 1/1;
- `lpar.inspect` 2/2;
- `lpar.power` 3/3;
- `lpar.decommission` 8/8.

Recovery reported CLEAN, and the before and after reads were identical. Both native
boot-started arms passed at the same commit.

### Free physical-volume listing (read-only)

`storage list-pvs` (#2102, [ADR 0402](adr/0402-classify-free-physical-volumes-from-guarded-reads.md))
has no arm. Its live check is the procedure below, which makes no HMC or VIOS write. It is not a
merge gate (ADR 0212), and it still needs the operator's authorization. Keep the outputs
private, because they contain PVIDs, location codes and lab names.

1. Run `uv run --no-sync python scripts/live_test_preflight.py --group storage` and confirm
   that the connection is ready. Do not start the arm it describes.
2. Run `uv run --no-sync hmcpctl storage list-pvs <vios> --system <system> --json` and save the
   output.
3. In one HMC SSH session, run
   `viosvrcmd -m <system> -p <vios> -c "lspv -field pvname pvid vgname -fmt :"`, then
   `viosvrcmd -m <system> -p <vios> -c "lspv -free -field pvname pvid size -fmt :"`, then
   `viosvrcmd -m <system> -p <vios> -c "lsmap -all -field vtd backing -fmt :"`.
4. Compare the rows:
   - every `free` row is in `lspv -free`, has no `vgname`, and backs no `lsmap` device;
   - every `volume_group` row has the same `vgname`;
   - every `mapped` row is a `lsmap` backing device;
   - every disk in `lspv -free` is `free` or `unknown` with a reason. Unexpected `unknown` rows
     are a finding to record, not a failure.

The procedure dispatches no arm and writes no results file, so there is nothing for
`scripts/live_test_recovery.py` to witness.

### Released volume-group lifecycle (one or two disks)

The private `vg-lifecycle` arm runs ST0 and ST42. Provide the managed system, `LIVE_TEST_SCRATCH_VIOS_NAME`, `LIVE_TEST_SCRATCH_PV_NAME`, independently released 16-hex `LIVE_TEST_SCRATCH_PVID`, and `LIVE_TEST_SCRATCH_VG_NAME`. The group must use the existing run-only scratch naming convention. Leaving all four scratch inputs empty disables the storage operation. Incomplete inputs fail. The arm verifies the guarded creation and removal of one group on one released disk. Without a second disk, it reports `ST42 positive extend` and `ST42 positive reduce` as SKIP.

The opt-in two-disk mode also proves a successful product extend and reduce (design: [ST42 two-disk membership](workflow/specs/2026-12-07-st42-two-disk-membership-design.md); custody: [ADR 0401](adr/0401-reserve-both-st42-released-disks.md)). Its exact prerequisites are:

- Both disks are on the same VIOS, `LIVE_TEST_SCRATCH_VIOS_NAME`, and the operator has released both for this run. Each is listed by `lspv -free` with volume group `None`, maps no virtual SCSI device on any VIOS, and belongs to no volume group on any VIOS.
- Disk A is `LIVE_TEST_SCRATCH_PV_NAME` with `LIVE_TEST_SCRATCH_PVID`. Disk B is `LIVE_TEST_SCRATCH_SECOND_PV_NAME` (`hdiskN`) with its independently confirmed 16-hex `LIVE_TEST_SCRATCH_SECOND_PVID`. Set both B inputs or neither. B must differ from A by name and by PVID. A second-disk input without a complete primary release fails.
- `LIVE_TEST_SCRATCH_VG_NAME` names an absent `hpvg<8 hex>` group.
- Neither disk has an outstanding reservation from an earlier attempt. Run recovery on any earlier result first.

The run performs exactly four storage writes, each after its own intent checkpoint: the PUT creating the group on A, a membership POST extending it to A and B, a membership POST reducing it to A, and the consented DELETE. Between steps, it compares the native and CLI inventories for both disks, unrelated groups and neighboring disks with the reserved baseline, and checks the group's CLI member list. The preflight verdict names both disks and the extend and reduce. If extend or reduce fails or cannot be confirmed, the arm records a FAIL row for that operation and does not delete the group. Both disk reservations stay outstanding, and recovery reports the attempt as unresolved. The operator then removes the run group by hand, after confirming its members.

Run `uv run --no-sync python scripts/live_test_preflight.py --group vg-lifecycle` before the named wrapper. Choose a fresh absolute results path and its derived `-observations.json` sibling under a private directory outside the checkout. For example, with a fresh operator-owned directory selected in `attempt_dir`, run `uv run --no-sync python scripts/live_vg_lifecycle.py --results-file "$attempt_dir/test-results-vg-lifecycle.json"`. Both files acquire private ownership markers. Keep the files in their original directory. Run `uv run --no-sync python scripts/live_test_recovery.py --results "$attempt_dir/test-results-vg-lifecycle.json"` after every attempt, including failures and interruptions.

The effective OS account's private disk reservation survives a changed process HOME or results path. A two-disk attempt reserves both disks: the attempt row is written to disk A's slot and mirrored to disk B's, and recovery completes a mirror left one write behind. If the mirror write fails while the attempt is being reserved, before any storage write, the result names no attempt and recovery cannot retire disk A's `reserved` row. Confirm that the row has no counts, then archive it by hand. An unresolved reservation blocks another named create and a conflicting legacy storage or vg-if-match create. Recovery classifies that refused legacy run as a pre-write outcome. Recovery checks the original result and endpoint, and, following a measured DELETE, independently compares the current target, disk and group inventories with the saved baseline. The recovery program sends no storage writes. A completed all-zero pre-write attempt can retire without querying storage. A missing or uncertain DELETE after a create requires preserving the reservation even when the group is absent. An independently restored partial run still reports an unresolved command exit. If the arm cannot record its terminal checkpoint, the report stays partial and the reservation stays outstanding. Preserve the original evidence for the operator if recovery cannot establish the disposition.

### The vg-if-match arm

The vg-if-match arm (subtasks 0 and 42, #1850, ADR 0328) answers whether the HMC enforces
`If-Match` on a VolumeGroup write, against a group the run itself creates. Each run needs its
own operator authorization naming the physical volume.

- **Inputs.** `LIVE_TEST_SCRATCH_PV_NAME`, one physical volume that `lspv -free` lists and that
  belongs to no group, and `LIVE_TEST_SCRATCH_VG_NAME`, a fresh `hpvg<8 hex>`.
- **Run.** ST42 creates the group only after its free/no-VG identity guards. It then GETs the
  group and POSTs the same body back through hmcpctl's own VolumeGroup write, with an
  `If-Match` that no ETag ever had (`"stale-<16 hex>"`). Only the HTTP status is kept, plus the
  `<Message>` and REST/HSCL codes of an error body.
- **Assertions.** ST42's four, plus `if-match-probe-decisive`: the POST answered 412 or
  succeeded. Any other answer, or a probe that cannot ask, fails that assertion and still
  cleans up.
- **After.** ST42's guarded `reducevg` removes the group, and its PV and group snapshots must
  equal the pre-run ones. Recovery witnesses it as subtask 42.

Live on V10R3 (2026-11-04, VIOS 4.1.2.00, commit `40f40259`, grant #28):
- **Result:** all 28 rows and all five assertions passed, recovery reported CLEAN, and the
  physical-volume and group reads before and after were identical.
- **Finding:** the stale-`If-Match` POST was accepted, so the HMC does not enforce `If-Match` on
  VolumeGroup writes (ADR 0328).

### The vdisk-resize arm

The vdisk-resize arm (subtasks 0 and 78, #1979, ADR 0399) grows a virtual disk and, when the
operator authorizes it, the media repository, through `hmc_extend_virtual_disk` and
`hmc_resize_media_repository`. ST40 is not reused because it maps its disk, and this arm
changes no mapping.

- **Inputs.** `LIVE_TEST_VDISK_VOLUME_GROUP_NAME` with at least 2 GiB free. Optional
  `LIVE_TEST_REPOSITORY_RESIZE_GIB`: the repository's target size in whole GiB.
- **Disk (`st78-disk-extend`).** ST78 creates one unmapped 1 GiB `hpctl<8 hex>` volume. The name
  is stored in the run's artifacts before the create, as ST40 does. It grows the volume to 2 GiB,
  reads the VIOS `lslv` (logical partitions (LPs) × PP SIZE must be 2048 MiB), deletes the volume,
  and compares `lsvg -lv` with the baseline. The assertions are `extend-accepted`,
  `vios-size-confirmed` and `free-space-reduced`. Cleanup passes only when the final listing
  equals the baseline.
- **Ownership ([ADR 0552](adr/0552-st78-disk-ownership.md)).** ST78 extends or deletes the volume
  only when a complete baseline listing lacks its name, the HMC accepted the create, and a
  complete listing after it holds the name. Without a usable baseline, ST78 SKIPs the disk before
  the create, and an authorized repository growth still runs. After a create without that proof,
  including a refused one, any volume stays, its name stays in the run's artifacts, the run
  records `MANUAL RECOVERY REQUIRED`, and the repository is not grown. The same happens when a
  deletion cannot be confirmed. Inspect the volume group and verify who created the volume before
  you change anything. A later run that restores the name keeps it and stops, even when a listing
  no longer shows it, because that listing can be from another VIOS or volume group. It creates no
  disk and does not grow the repository. The listing it prints and recovery read only the VIOS that
  run selected, so check the volume group on every VIOS of the system. After you resolve the
  volume, move aside every saved results file that holds the name before you rerun:
  `test-results-vdisk-resize.json`, and `test-results-vmedia.json` or `test-results-round2.json`,
  which the runner reads when the first is absent.
- **Repository (`st78-repository-resize`).** This runs only when
  `LIVE_TEST_REPOSITORY_RESIZE_GIB` is set, and only when it is exactly one GiB above the
  repository's observed `RepositorySize`. Otherwise it SKIPs, so a rerun never grows the
  repository again. The growth is **permanent**: a repository cannot shrink, and the row records
  `cleanup: not-required`. The assertions are `resize-accepted`, `size-read-back`
  (`RepositorySize` from a fresh read), `vios-size-grew` (`lsrep` `Size(mb)` grew but not past
  the target; it reports the file system, which can read below `RepositorySize`) and
  `media-kept` (the `lsrep` media rows are unchanged). Each run needs its own operator
  authorization naming the target.
- **After.** Recovery witnesses ST78 as it does ST40, for the scratch volume. It reports any
  `hpctl<8 hex>` volume in the group for inspection and does not decide who created it.

### The bare-cec arm

The bare-cec arm is the release path end to end. It creates a partition, assigns
it a dedicated slot, powers it on once with no profile and records what that does,
and activates it to SMS. It then reads its reference codes and console and runs
the PowerOff variants, including an `osshutdown` it expects the HMC to refuse.
Last, it unassigns the slot and deletes the partition.

- It reads the same four `LIVE_TEST_DEDICATED_PCIE_*` keys as the dedicated arm.
  With no DRC index configured it takes the first free slot, whatever its kind.
- It SKIPs unless `HMC_AUTHORIZE_POWER_OPERATIONS=true`, so its evidence covers
  the ownership-guarded power path.
- `LIVE_TEST_ACCEPT_PLATFORM_DUMP=true` lets it run `dumprestart`, which crashes
  the partition and takes a platform dump. Unset or `false` skips that one step.
- Run it on its own. In an `all` run the dedicated arm runs first, and bare-cec
  SKIPs rather than record a second fixture over the one the recovery check reads.
- Its create, PowerOn, console, PowerOff and delete steps are judged rows, not
  observations: the lpar-power arm owns those operations' evidence (#1346).

### Observations

The SR-IOV and dedicated arms record their verified steps through the same
observation path as the bare-cec arm. Scenarios are `st23-sriov-logical-port`,
`st29-dedicated-pcie`, `st29-pcie-inventory` and `st36-io-slots`. A run from a clean committed tree,
with both `LIVE_TEST_ENV_*` keys set, writes them to
`test-results-<arm>-observations.json`. Keep that sidecar private. After recovery,
follow the [filtered matrix and reviewed history append procedure](capabilities/README.md#recording-an-observation).

The dedicated arm's create and delete steps (rows 30 and 34) are judged rows,
not observations: the lpar-power arm owns those operations' evidence (#1389).

An SR-IOV call that changed nothing records no observation. From a profile
that reads `none`, only the assign is observed. To observe the unassign as
well, start with the profile already listing the test port; the baseline check
admits that state.

## 3. Produce the evidence

For a core release, compare the matrix's full tested SHA to the intended tag SHA.
Publish only passing, complete consumer-required core coverage as release
qualification. A later documentation, history or metadata commit has a different
SHA: retain the original attribution, and authorize a new run if that later commit
must become the candidate. Keep the final-run matrix outside the immutable tag
candidate and publish it with the release; append history afterwards without
claiming the append commit was tested. The tagged package may carry earlier
history; use the release matrix for its `verified-at-vX.Y.Z` claim.

The release-window command does this only after section 4's recovery checks and
independent after-baseline comparisons pass. For an authorized manual arm, complete
those checks first, then generate its matrix:

```sh
uv run --no-sync python scripts/live_test_evidence.py test-results-dedicated.json
```

This prints a Markdown matrix stamped with the commit the run executed on.
**Paste that, not a hand-copied table.** A transcribed matrix carries no commit,
so nothing marks it stale when the branch moves — which is how PR #869's matrix
survived two weeks and a merge that left the arm unable to import.

If it refuses with "cannot be attributed to a commit", the document has no
`run.tested_commit`. A `vnic-creation-policy` record refuses the same way when it
is not a complete recovery record. In that case, render that case's recovery
record instead (see [the #1856 outcomes](#recorded-source-outcomes-1856)). A
refused document cannot support a release claim. After recovery, obtain
authorization for a new attempt using the current runner before trying to replace that evidence.

If the header says **tree was dirty**, the candidate tree had uncommitted
changes, so the SHA does not name the code that ran. Do not cite it as clean
candidate evidence. Recover first; a replacement run needs a clean committed candidate
and explicit operator authorization.

If the matrix opens with **PARTIAL run**, an exception or interrupt stopped the
run, or the file does not confirm that it completed. The script still renders it, because the rows it recorded are attributable
to the commit, but the selection line reads `Subtasks selected (not all ran)`
and the time reads `Interrupted`. When completion is unconfirmed, they read
`Subtasks selected` and `Recorded`. Cite it as an interrupted run, never as a
complete one, and keep the PARTIAL line when you paste it.

The matrix deliberately omits each row's `data` and `note` and the document's
`hmc` block. Those carry HMC-derived text — hostnames, account names, ISO
names, location codes — and are redacted only on FAIL rows. **Do not paste the
results JSON itself into a pull request, issue, or any public location.**

### CLI coverage

The bare-CEC arm also runs the installed CLI's `lpars state`, `lpars refcodes` and
`jobs show` paths against its existing fixture and activation job. Their asserted
`record_verified` observations remain separate `cli_observation` raw result rows;
they retain distinct CLI scenarios and do not substitute for MCP assertions. The private
window summary reports `exercised: bare-cec CLI at candidate` or an explicit CLI gap
for each claim. A dry run reports gaps because no wrapper has run yet. Remaining
wrappers are unverified; historical v0.1.0's 15 claims remain MCP-only. Cite the
actual candidate and state the CLI gaps in release evidence.

## 4. Confirm the system is clean

Run this after every attempted arm, including one that looked fine, before the next
arm or positive history append. The release-window command does so automatically. Pass the arm's
own results document:

```sh
uv run --no-sync python scripts/live_test_recovery.py --results test-results-dedicated.json
```

After the other arms pass `test-results-<arm>.json` the same way: `vmedia-repository`, `vmedia-boot`,
`bare-cec`, `round2`, `sriov`, `profiles`, `users`, `vios-backup`, `pcm`,
`network`, `network-core`, `lpar-config`, `storage`, `storage-attach`, `vmedia-core`, `dedicated-core`, `lpar-power-core`, `lpar-power`, `provision-boot`,
`native-ubuntu-boot-started`, `native-rocky-boot-started`, `logical-workflow`,
`vg-if-match`, `vdisk-resize` or `vmedia-media-change`.

The check reads the subtasks the run dispatched from the document, and witnesses
these sets of them:

| Subtasks | What it reads |
|---|---|
| 16–22 (vmedia-repository, vmedia-boot, default and older vmedia runs) | the test partition left running, its pending boot string changed, a medium of the run's still mounted to it or still in the repository, a VIOS vSCSI server adapter toward it with no mapping, the media repository the run created, and one that it may have created (an older file must prove its claim by its create and delete rows). For a file of either named group recovery exits 2 on the damage listed for vmedia-core below, or when the record of the repository, boot order or power is unreadable |
| 16, 18, 19, 22 (vmedia-core) | the same reads as for 16–22. It also looks for the medium that each upload and create row names, because a finished run keeps no other record. Recovery exits 2 for a file whose group or row label is a list or an object, whose group and subtasks disagree, that does not say whether the run completed, that lost its system, partition or ISO name, its record of the run's media or the rows of a step, or that claims a repository or boot order. It still runs every check the file allows |
| 71 (vmedia-media-change) | everything 16–22 reads, for its own two media and its power-on, and a virtual optical device toward the test partition mapped with no medium |
| 11 (users) | any HMC user named `hmcpctl-live-*`, whichever run's document you pass |
| 23 (sriov) | the configured logical port and its physical parent, plus the partition profile’s `sriov_eth_logical_ports` |
| 24–25 (dedicated, bare-cec) | the main partition or create-time probe carrying this run's marker, the selected slot still owned, or the main profile's `io_slots` off the baseline. Recovery exits 2 for a file that shows a selected slot but lost its run marker, partition name or slot, or holds one that no run writes, even when its group and dispatch list are lost too, for one that holds such a value in a form other than text, and for one whose group or row label is a list or an object. It still runs every check the file allows |
| 29 (dedicated-core) | nothing on the HMC: the run only read. A completed file is clean when its group, subtask and rows are the read-only route's and it records no fixture; otherwise recovery exits 2 |
| 37 (vios-backup) | the run's backup still in the VIOS catalog, the test partition's disk mapping missing, and a final read the run recorded as off its baseline |
| 39 (lpar-config) | on the release route also verify the original guest and system with the approved digest. Both routes check any partition named `hmcpctl-live-lpar-*` on the run's system, whichever run left it |
| 0, 3, 40 (storage-core, storage-attach) or 0, 3, 40, 42 (storage) | a mapping (its virtual target device) backed by an `hpctl<8 hex>` volume, such a volume still in `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`, and a VIOS vSCSI server adapter toward the test partition with no mapping; 0 and 3 only read; ST42 also reports `hpvg<8 hex>` groups or unresolved pending restoration |
| 78 (vdisk-resize) | everything 40 reads: an `hpctl<8 hex>` volume left in `LIVE_TEST_VDISK_VOLUME_GROUP_NAME` or mapped. The repository growth is permanent and has nothing to witness |
| 41 (lpar-power-core, lpar-power) | any partition named `hmcpctl-live-pwr-*`, running or not; on each VIOS, any mapping backed by an `lppwr*` volume, any vSCSI adapter serving a `hmcpctl-live-pwr-*` partition, and any `lppwr*` volume left in the configured volume group (read with the one admitted `viosvrcmd … -c 'lsvg -lv <group>'` command). Recovery exits 2 for a file whose group or row label is a list or an object, whose group and subtasks disagree, or that lost its system name or volume group. It still runs every check the file allows. A volume group that no VIOS lists gives a `NOT CHECKED` line |
| 72 (provision-boot and the native boot-started groups) | everything 41 reads, with the same exit 2 for a damaged file, plus the run's installer medium (`hmcpctl_<12 hex>.iso`) still in the media repository; a run that recorded the provision call but no medium name reads as unreadable, not clean |
| 73 (logical-workflow) | everything 41 reads, with the same exit 2 for a damaged file |
| 2, 9 (network) | a network on the run's test VLAN, the test partition's client adapters off the run's baseline, the serving VIOS's FC-port labels off their originals, and a vFC group label named `hmcl-*` |
| 2, 9 (network-core) | a network on the approved VLAN or with the run's name prefix for it, and the test partition's client network adapters off the run's baseline |

After a `network` or `network-core` run with an approved target, recovery reads the system by the
approved UUID and requires the run's system name on it. If the file lost the target, or the UUID
cannot be read or has another name now, it prints that the virtual networks and the rest of the
network arm were not checked, and exits 2. It does not look for the system by name. Find the
system with that UUID and check it by hand.

A complete current round2 run carries a fresh producer baseline. Recovery validates
its scope against the run, independently recaptures system/VIOS tables and compares
the original partition's description and profile compatibility. ST14 now provisions
and removes a temporary owned partition/disk while retaining the configured originals;
its residue or identity drift fails recovery. Missing legacy or malformed producer
witnesses are unreadable, never clean. Other unsupported dispatched subtasks print
`NOT WITNESSED`.

| Exit | Meaning |
|---|---|
| 0 | every dispatched subtask is witnessed and nothing is left behind in what was checked. A `NOT CHECKED` line names what was not |
| 1 | something is stranded. Follow the reported recovery guidance after checking ownership |
| 2 | some state could not be read, the run dispatched subtasks the check does not witness, the file has rows but an empty dispatch list, a row names no subtask that the runner writes or one that the dispatch list does not explain, or the file does not confirm that the run completed (`run.partial` is not `false`), even when something is also stranded — **this is not clean** |

For **SR-IOV**, use the original connection and live settings. Recovery
matches the saved HMC identity and target before reading the logical port
and profile independently. It requires one unconfigured port on the expected
adapter and physical port, with no owner or capacity, and one matching
partition profile reporting `none`. If either layer still has an assignment,
check ownership before taking action. Leave another partition’s port alone.
Incomplete evidence, ambiguous reads and identity mismatches hold the window
with exit 2, including when the other read found residue.

**A rerun does not clear a port that an earlier SR-IOV run left behind.** When a
baseline check stops the arm, the arm only reads the port and the profile. It
records a FAIL if either holds an assignment or cannot be read, and a SKIP for a port
the inventory does not list. It sends no write.
The rerun also replaces `test-results-sriov.json`, so copy the earlier run's file
first. Before removing an assignment by hand, check who made it:

1. In the earlier file, the `config` and `hmc` blocks name the same HMC, system,
   partition, adapter, physical port and logical port.
2. That file has a `hmc_assign_sriov_logical_port` row for subtask 24 with status
   PASS and `changed` true. A FAIL row saying the assignment could not be verified,
   or an interrupted run without the row, does not settle it: the port may or may not
   be that run's.
3. That file has no `sriov final inventory check` row for subtask 28 with status PASS.
   Such a row shows that the earlier run already removed its own port, so a port
   assigned now is not that run's.
4. The port's current owner and capacity are the ones that run assigned, and the
   system's administrators confirm that nobody has assigned the port since. The
   owner's name alone is not proof.

The arm never adds a port to the profile. Treat one listed there as someone else's
unless you put it there for the run. If any check fails, leave the assignment alone
and ask the system's administrators to decide.

Exit 2 remains expected after profiles, pcm and `all` runs. For those,
check the unwitnessed subtasks by hand:

- **profiles**: compare an independent `lssyscfg` read with one taken before
  the run. That read covers the test partition, every profile on the system
  (`lssyscfg -r prof -m <system>`) and the VIOS `msp` flag. It should match
  line for line as a set: the HMC reorders a partition's profiles after a
  restore. The backup file `hmcpctl-live-st10` is the one expected addition.
- **pcm**: `hmcpctl metrics prefs ManagedSystem <system>` matches the read saved
  before the run.

Manual inspection does not convert exit 2 into an automated release-window pass.
Keep the window held if its selected arm lacks a complete witness.

The check issues no mutating call. When it reports something stranded, run the
command it prints yourself, then run the check again.

Exit 2 still prints anything it had already confirmed, and every class it could
read, so treat its findings as real and each `NOT READ` line as unknown. A run
that ends on exit 2 has not been shown clean by anything — check the rest of the
system yourself.

The header names the run the document came from: its group, commit and finish
time. A run that an exception or interrupt stopped still writes its results
document, marked `"partial": true` in its `run` block. Its rows end where the
run stopped, so a call cut off mid-flight has no row. On such a document the
header starts with PARTIAL and says when the run was interrupted, the check
never prints CLEAN, and it exits 2 whatever it found. Check an interrupted run
by hand as well.

A file saved before #1336 has no `partial` marker, so it cannot show that its run
finished. Recovery then says `completion unconfirmed` and exits 2, for every group.
To settle such a file by hand:

1. Require a report without a STRANDED or NOT READ line. For a NOT WITNESSED line, check the
   named subtasks by hand, as described above for the profiles and pcm arms. For a NOT CHECKED
   line, read each volume group that the run used, on each VIOS:
   `viosvrcmd -m <system> --id <VIOS id> -c 'lsvg -lv <group>'`. Files that dispatched subtask 23
   or 42, and files of the `vmedia-core`, `vmedia-repository` and `vmedia-boot` groups, cannot
   pass this step without the marker, and the message they print can hide other damage. Do not use
   the report of such a file: read everything in step 3 yourself.
2. In the file's `results`, look for the rows of the arm's last step, such as its
   deletes and its final comparison. If they are missing, treat the run as interrupted.
3. Look on the system for what the table above lists for the file's subtasks, and
   record what you read. Do not add the marker to the file.

A `NOT READ  results row N` line counts the file's rows from 1. The row's subtask is damaged, or
`run.subtasks` lists nothing that writes such a row. Read the row in the file, find what its tool
changes in the table above, and check that on the system by hand. An arm with its own recovery
procedure prints this line too.

An arm with its own recovery procedure prints its own messages instead of this report; follow that
arm's section. `partition-profile-contract` settles an interrupted run from its journal, so its file
can exit 0 when `partial` is `true`, but not when the marker is missing.

For PCIe recovery, the check looks up the main partition and the dedicated
arm's create-time probe independently. It derives the probe name by adding
`-createtime` to the saved partition name. A matching name alone does not
establish ownership. Recovery only reports a partition for deletion when
its marker matches. Verify the run marker before acting.

A retained probe can be the only partition left, even when inventory says the
slot is free. The report gives its state and whether its profile lists the slot.
In the PCIe remedies, `hmc` marks a command for the original HMC. Run each
native command separately there, omitting that prefix.

If necessary, shut the probe down and wait for Not Activated. Remove the slot from
the profile if listed, confirm its removal, then delete the probe. If a read
fails, check by hand before acting on the findings that recovery could confirm.

Run the check from the run's tested commit. If that checkout only checks the
main partition, its CLEAN report cannot rule out a retained probe. For an
earlier dedicated run, also check the derived probe name, marker, state and
profile by hand before treating the run as clean. A partition that carries your marker
in an ownership stamp this checkout cannot parse, such as one written before the
`hmcpctl` rename, exits 2 rather than being reported clean.

The vmedia classes key on the configured test partition (`LIVE_TEST_LPAR_NAME`
as the run recorded it), not on a marker. A medium is the run's only when its
artifacts name it (`vmedia_blank_name`, `vmedia_iso_name`), or in a `vmedia-core` file its
upload or create row; the configured ISO name alone never is. An unmapped server adapter toward
that partition is reported whoever left it. REST shows such an adapter only as a mapping holding just its
server adapter, with no partition link, so `storage list-mappings --lpar` never lists
it; the `lshwres` listing is the witness (#1250).

## If something goes wrong mid-run

Stop. The arm's cleanup refuses to mutate anything whose ownership it cannot
confirm, so an interrupted run leaves its traces in place rather than deleting
something it did not create. That is the safe outcome. A run that finishes,
even with failed rows, writes its results document, and step 4 is what tells you
what is there. A run you interrupt, or one an uncaught error ends, writes a
partial document (`"partial": true` in its `run` block) that holds the baseline
and run marker gathered before the stop. Its rows can miss the call that was in
flight, so also check what its arm changes by hand.

Never hand-delete a partition because its name looks like a fixture. Check the
marker first.

A bare-cec run interrupted after activation can leave its partition running.
The recovery check reports it, but deleting a running partition fails. Power it
off first with `chsysstate -m <system> -r lpar -n <partition> -o shutdown --immed`.
Then remove the slot and delete the partition with the commands the check prints.

## If a check reports a difference that is only letter case

The HMC spells a UUID in hexadecimal, and `ABCD…` and `abcd…` name the same resource.
Some tests still compare whole saved records, or a digest of them, as text. If the HMC
changed only the letter case of a UUID between two reads, these tests would report a
difference that is not real. No capture shows an HMC doing this. The tests never treat
two different resources as one because of it.

| Test | What you would see |
|---|---|
| `round2`, `round2-core` | the recovery check reports `round2 baseline drift` and tells you to restore by hand. It prints neither value: compare `artifacts.lp3_baseline.round2_snapshot` in the results file with a new capture first |
| any arm followed by `live_test_baseline.py compare`, as in a release window | the comparison exits 1 and its `DRIFT:` line names `vios`, `vios_groups`, `vios_volumes` or `vios_mappings` |
| `lpar-power`, `provision-boot`, `native-ubuntu-boot-started`, `native-rocky-boot-started`, `logical-workflow` | the row `system baseline compare` fails with cleanup `failed`, and only a partition UUID in `vios_mappings` differs. In `lpar-power` and `logical-workflow` the decommission assertions `dry-run-changed-nothing` or `storage-mapping-absent` can fail too |
| `lpar-power` with `--detach-probe` | a `detach probe stop` row that names a changed mapping or inventory. The scratch partition and its disk are kept |
| `storage`, `storage-core`, `storage-attach` | `VIOS storage mappings differ from the baseline`, or a stop that keeps the run's disk |
| `vmedia`, `vmedia-core`, `vmedia-media-change` | `VIOS storage mappings differ from the baseline` |
| `network` | a `network baseline compare` row fails, a cleanup stops with a manual recovery row, or recovery reports client adapters off their baseline |
| `vios-ame-source`, `vios-boot-source` | only `SOURCE ONLY: stopped` or `SOURCE ONLY: held`. Compare the snapshots in the private output. If the second preflight stops at a changed baseline, it saves no snapshot: see step 1. A stop before the deletion leaves the run's VIOS in place |
| `client-ethernet-update` | the output's `errors` say `ST69 phase stopped` before anything was sent, or its `result` is `observed_drift` after the change |
| `vnic-creation-policy` | status `MANUAL_RECOVERY`. The `reason` in the private output says that the target is not `uniquely and consistently contained`, because two reads of its whole record differ, or that a baseline or the fixture differs or changed. The run's vNIC or fixture partition can stay in place |

Check it before you change anything:

1. Take the two values from the failed row, the results file or the private output. For a digest, compare
   the snapshots that the preflight and the run saved. Some tests stop before they save the
   second value. Then read the same resource again without changing it. For
   `vios-ame-source` and `vios-boot-source`, compare the last snapshot that the capture or
   recovery saved. If only the second preflight stopped, a new first preflight, with its own
   packet, its own window directory and no approved digest, saves one. If you cannot see
   both values, treat the difference as real.
2. Compare them again with the letter case of the UUIDs ignored. Names, numbers, slots and
   the rest of each link must be equal as they are.
3. If nothing else differs, it is the same resource. That does not prove that the run
   created it. Remove what the test kept only with a command that the test or the recovery
   check printed for that purpose, after you confirm the run's marker. If a message says to
   inspect only, or there is no command, leave the resource and ask its owner.
4. The recovery check can report the same difference again, and the run still counts as
   failed. Report the finding with both spellings redacted.
5. If anything else differs, the difference is real. Follow the section above.

## Recording the result

A live matrix is evidence **only for the commit it ran on**. When quoting one in
an ADR, a pull request, or an issue, quote the commit with it. Before trusting
an existing matrix, check whether the branch has moved since.

Redact before posting anywhere public: hostnames, IP addresses, serial numbers,
U-code location strings, usernames, internal domain suffixes. The evidence
script's output is already filtered for this; anything you add by hand is not.

## Capturing an HMC's vocabulary

This is a separate, read-only procedure. It records what an HMC answers to every
read hmcpctl makes, so `just live-vocabulary` can check `src/` and `tests/`
against real answers instead of guesses (#1202). It creates, changes and deletes
nothing: a guard refuses any REST method but `GET` (logon and logoff excepted)
and any command not starting with `ls` before it is sent.

The output is raw HMC data: hostnames, serial numbers, location codes, account
names, and answers that name a secret keyword, which the default capture would
have blanked. Write it to a private directory **outside every repository** (the
sweep refuses one inside a git work tree), and never commit or paste it.

1. Sweep one HMC profile. `--system`, `--lpar` and `--vios` are optional; without
   them the sweep picks the first operating system, a running partition on it and
   a VIOS on it.

   ```sh
   uv run --no-sync python scripts/live_capture_sweep.py \
     --out ~/hmc-live-evidence/<date>-<profile> --profile <profile>
   ```

   It writes `sweep.capture.jsonl` and `tools.capture.jsonl`. A tool whose required
   parameter the sweep cannot supply is logged as a `skip` naming the parameter.

2. Tokenize. Pass every lab name, host prefix and site word that could appear in
   the output as `--private`. Collected names are tokenized first, so a partition
   named after a lab system keeps its system token (`sys-R1-lp3`); a `--private`
   match elsewhere replaces the whole word it sits in. The export fails, writing
   nothing, when a match survives or a `<REDACTED-PRIVATE>` token is left joined to
   the rest of a word, and does the same for any collected name, URL host, IP
   address, location code, device id, session value or SSH key.

   ```sh
   uv run --no-sync python scripts/live_capture_export.py tokenize \
     ~/hmc-live-evidence/<date>-<profile>/*.capture.jsonl \
     --out ~/hmc-live-evidence/<date>-<profile>/corpus.json --private '<lab-pattern>'
   ```

   The corpus is still private: it keeps every response body.

3. Derive the committed files, one vocabulary and one enum list per HMC release
   and system, named for both (`v11r2-p11-9824-42a`). `enums` needs the corpus to
   hold the `Enumerations.xsd` read the sweep makes.

   ```sh
   C=~/hmc-live-evidence/<date>-<profile>/corpus.json
   V=tests/fixtures/live/vocabulary
   P=v11r2-p11-9824-42a
   uv run --no-sync python scripts/live_capture_export.py enums "$C" \
     --firmware V11R2 --out "$V/enums-$P.json"
   uv run --no-sync python scripts/live_capture_export.py vocabulary "$C" \
     --enums "$V/enums-$P.json" --firmware "$P" \
     --source '<date> read-only sweep: HMC <release> managing a <family> <model>' \
     --out "$V/$P.json" --private '<lab-pattern>'
   ```

   A corpus tokenized from several raw captures names each one with its own
   `--source`, in the order passed; each becomes one entry of the vocabulary's
   `sources`.

   Read the vocabulary diff before committing it: name-bearing elements and fields
   keep only their shape (`<text>`, `<int>`, `<uuid-upper>`), so a literal that
   looks like a name is a bug in the exporter, not data.

4. Run `just live-vocabulary`. A new capture can retire allowlist entries, which
   the gate then reports as stale; delete them, or regenerate the list with
   `uv run --no-sync python scripts/check_live_vocabulary.py --write-allowlist`,
   which keeps the reasons of entries that still apply. Give every new entry a
   reason that cites #1202. A test value that is deliberately not an HMC answer
   is not allowlisted: end its line with `# live-vocabulary: allow <reason>`.

### Reproducing indexed V9R2 SP953 schema evidence

Use the retained, extracted private capture with `index.json`, `summary.json`
and `schemas/` at its root. Check the private archive against the capture
maintainer's SHA-256 receipt before using its extracted files. Keep the
directory outside Git. Set `capture` below to that directory. The command
checks every indexed route, member, byte count and SHA-256 before publication.

```sh
capture=/path/to/private/extracted-capture
uv run --no-sync python scripts/live_capture_export.py enums "$capture" \
  --firmware V9R2SP953 --out tests/fixtures/live/vocabulary/enums-v9r2-sp953.json
just live-vocabulary
```

Use the repeatable `--private REGEX` option for site-specific names and review
the diff before publication. A matching private pattern rejects the output.
The fixture identifies build `2211040014` and records 171 nonempty schema
sources, 138 enum types and 733 literals. Eighteen indexed HTTP 200 responses
had zero bytes. The catalog declares its types without a target namespace.
The element references name types in the UOM namespace, and the captured
declarations do not establish that those types belong to UOM. The fixture
therefore has an empty `elements` map. Runtime support and transitive schema
closure need separate evidence.

`just setup` also links the ignored, optional `docs/refs/` API reference
from the main checkout when available. The exporter reads the capture
directory supplied on the command line. CI exercises it with synthetic
captures and checks the committed sanitized fixture.

### Adding a capture to an existing pair

A committed vocabulary is derived output, so a new capture of a pair that already
has one is added by re-deriving, never by merging its rows in by hand: rows
merged by hand are lost the next time anyone re-runs the derivation.

1. Keep the new raw capture beside the pair's other raw captures, in the private
   directory its export script reads. `tests/fixtures/live/README.md` names the
   pairs whose raw captures and export script are retained, and where; treat a
   pair it names none for as having none, and re-capture that pair in full
   instead.
2. Add the raw file to that script's `tokenize` inputs, and add a `--source`
   naming it to its `vocabulary` command.
3. Re-run the script, so every raw capture is tokenized in one pass into one
   corpus and the enum list and vocabulary are derived from it.
4. Read the diff and run `just live-vocabulary`, as in steps 3 and 4 of
   "Capturing an HMC's vocabulary". A re-derivation can drop rows only an input
   you no longer hold produced; list them in the pull request.

## Migration and remote-restart verification obligations (#631)

The six existing operation variants below have offline contract coverage, but no
native migration/restart observation. Their catalog evidence arrays remain empty.
Implementation refers to these current controls, not the complete IBM command/API
families; missing API options remain with #638/#698. No HMC release, POWER family,
firmware, license, topology or cross-HMC combination is verified by these tests.

| Operation | Existing scope to exercise | Required postcondition |
| --- | --- | --- |
| `lpar.migrate_validate` | Destination selector, optional target profile and wait time; optional job wait | Correct source partition and destination; terminal validation outcome; partition stays on source |
| `lpar.migrate` | Same destination controls; validation first by default, explicit bypass available | Validation precedes submission unless bypassed; successful partition is on destination and absent from source |
| `lpar.migrate_affinity` | Caller-supplied source/destination scores, capability and explicit warn/fail; canonical validation first | Rejected preflight submits no validation/migration; admitted preflight retains its outcome beside the migration job |
| `lpar.migrate_abort` | Owned source partition; optional job wait | Abort job belongs to the selected partition; reconcile actual partition location and migration state |
| `lpar.migrate_recover` | Owned failed-migration partition; optional job wait | Recovery job belongs to the selected partition; reconcile actual location, state and connectivity |
| `lpar.remote_restart` | Explicit validate/recover/restart/cleanup/cancel, source system, target name or UUID, restart-only current data and cleanup-only retained devices | Exact source/target/partition identity in the request; mode-specific terminal outcome and independently checked location/state |

These bind the exact reference rows in `docs/capabilities/operations.json` for
`lpar.migrate_validate`, `lpar.migrate`, `lpar.migrate_affinity`,
`lpar.migrate_abort`, `lpar.migrate_recover` and `lpar.remote_restart`.
Both retained REST corpora document partition-scoped Migrate, MigrateValidate,
MigrateAbort, MigrateRecover and RemoteRestart jobs. The RemoteRestart page lives
under `managedsystem-jobs`; that directory does not require a managed-system URL.
Availability still depends on actual HMC/platform capabilities; the references'
POWER10/POWER11 presence is not a tested version/transport matrix.

A reproducible native attempt requires this ordered procedure:

1. Obtain explicit approval for a source/destination managed-system pair, owned
   disposable partition, operation/modes, maintenance window and recovery plan.
   Record HMC builds, firmware, POWER family, mobility/restart licensing, VIOS/RMC,
   storage/network mappings, ownership token and authorized target scope privately.
   Cross-HMC transport/authentication must be approved separately when applicable.
2. Freeze the candidate SHA and confirm the installed/deployed build matches it.
   Capture independent source/destination partition, state and mapping baselines.
   Use UUIDs for both systems and the partition so duplicate names cannot select
   another resource. Keep raw identifiers and results private.
3. Follow this document's preflight → named arm → recovery sequence, with the
   applicable arm's configuration and exact mutation boundary approved first.
   **Current gap:** no registered migration/remote-restart arm dispatches this
   matrix. Stop at that prerequisite; do not substitute an unrelated arm or an
   ad-hoc mutating command. This procedure grants no hardware authorization.
4. An applicable authorized arm must call the existing MCP operations named in
   the table, retain submitted job IDs/hrefs and assert the listed postconditions
   using independent reads. Exercise validation before migration and preserve the
   affinity outcome. Attempt abort only during an observed in-progress migration;
   a migration that wins the race does not prove abort. Exercise recovery and the
   restart modes only for the partition states covered by the approved plan.
5. After success, failure or cancellation, run recovery and compare both endpoint
   baselines before another attempt. A terminal job is not proof of partition
   health or successful cleanup. Preserve partial/canceled outcomes and operator
   recovery requirements; do not infer rollback or automatically resubmit.
6. Generate filtered evidence with `scripts/live_test_evidence.py` only when an
   applicable arm supplies asserted observations and recovery proof. Keep the
   native pair/arm, version/topology and mode obligations open on #631 until then;
   unrun, skipped or failed outcomes cannot become passing live evidence.

Offline tests simulate unreachable destination resolution, cancellation and partial
completion without disrupting hardware. They preserve source/job attribution and
propagate failure details; they do not prove native recovery or destination health.

## Focused backup-artifact proof (#1726)

This arm requires separate operator authorization for one managed system and
HMC 10.3.1061.0 or later with the supported complete inventory shape. Confirm
the deployed revision equals the candidate HEAD; retain that revision and the
private baseline. Do not substitute the broad `profiles` arm: it performs a
system-wide restore. The focused arm performs no restore or initialization.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group profile-artifacts
uv run --no-sync python scripts/live_profile_artifacts.py
uv run --no-sync python scripts/live_test_recovery.py --results test-results-profile-artifacts.json
uv run --no-sync python scripts/live_test_evidence.py test-results-profile-artifacts.json
```

Use the configured explicit system and connection in the normal validated live
configuration. First retain a complete baseline of the selected system's backup
names and identify required recovery artifacts. The arm refuses before creation
if inventory is unavailable or any `hmcpctl-live-prof-` scratch artifact already
exists. It creates one `hmcpctl-live-prof-<16 hex>` backup with overwrite disabled,
asserts its exact listed name and asks the dedicated delete operation to remove
only that name. The operation checks a complete pre-list and successful-job fresh
absence readback. The scratch file is disposable and is never used for restore.

The optional `.env` setting `LIVE_TEST_PROFILE_ARTIFACT_SUFFIX_HEX_LENGTH` accepts
only `12` or `16`; it defaults to `16` and ignores exported values. The default
name has 34 characters. An explicitly approved diagnostic run may select `12`
for a 30-character name with the same prefix and character classes. Preflight
prints the selected shape and length; saved results record the integer setting.
Older saved results without the setting retain the default of 16. Both lengths
use the same collision refusal, exact-name REST deletion and prefix recovery.

A V11R2 SP1120 attempt at `cfbdb5aee9f67132050f4b2aaca05e9d4aceb326`
created and listed its 34-character scratch backup, but the REST delete job
rejected its exact unpadded `file` value with `REST019C`. Separately authorized
CLI cleanup restored the original inventory. The rejection's cause remains
unestablished; the shorter option tests a hypothesis and is not a filename-limit
fix or evidence of a universal maximum. Each further attempt requires its own
exact-candidate grant. No SSH deletion fallback or cleanup retry is added.

An uncertain create, failed list or inconclusive deletion is a failed attempt,
not permission to retry or remove another file. Run independent recovery after
success, failure or interruption. It re-lists the selected system and reports
reserved-prefix residue without deleting or restoring anything. Unreadable
inventory or missing system identity cannot report clean. Inspect any retained
backup and the private run before separately authorizing exact-name manual cleanup;
keep required recovery artifacts. Offline tests cover collision, invalid names,
failed restore/cleanup and ambiguous outcomes; they are not passing native arms.

The evidence generator stamps the actual tested commit and filters identifiers.
Keep raw results private. Not-run/skipped/failed is not passing live evidence,
and no artifact operation is promoted merely because its source-format read
was captured. No native run is authorized by this procedure's presence.


## Metadata-only system-profile source capture

This narrowly selected source arm captures the unknown GetSystemProfiles association response.
It is not the system-profile product lifecycle or passing activation evidence. It references
exactly two existing regular AIX/Linux partitions and their differently named contained
profiles without changing their profiles, power, descriptions, ownership or defaults. Only
one unique scratch **system profile** is created, read and deleted. There is no Update,
activation, validation, restore, arbitrary command or generic job parameter surface.

A private immutable candidate packet binds the configured connection, host, managed system,
two partition/profile identities, names, power and ownership observations, and reserved scratch
name. Its SHA-256 is pinned by the operator. Existing unowned reference targets need explicit
source-only approval; the arm does not stamp them or bypass product ownership policy.
The flags below are operator assertions, not credentials or proof of permission. Obtain and
record the exact native grant before capture; interface approval alone is insufficient.

On the isolated, exact deployed source-probe revision, use private paths outside the checkout:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group system-profile-source \
  --packet "$PACKET" --packet-sha256 "$PACKET_SHA256"
```

Preflight resolves and checks the effective pinned host/port before client construction or
authentication, then only reads the exact contained references and name-only namespace.
It rejects changed bindings, profile association, power/ownership observations or scratch-name
collision. It does not load a fallback default scenario or infer an execution grant.
Only after the operator approves the exact targets/effects, source revision and cleanup:

```sh
uv run --no-sync python scripts/live_system_profile_source.py capture \
  --packet "$PACKET" --packet-sha256 "$PACKET_SHA256" --output "$PRIVATE_NEW_DIRECTORY" \
  --grant-packet-sha256 "$PACKET_SHA256" --references-approved --exclusive-writer-window
```

The coordinated writer interval begins before preflight and continues through terminal job and
cleanup reconciliation. The arm checks complete member-profile/name/power/ownership baselines
and scratch absence again immediately before Create. A bounded private atomic journal records
partial execution before submission, submission identity and terminal results separately.
Failed/warning/nonterminal status, nonzero return code, interruption, ambiguity or drift stops
further domain writes; there is no replay or automatic rollback. Retain the journal and job
handles for manual reconciliation. A timeout does not cancel the job or release coordination.
Only definite scratch creation followed by unchanged member baselines and exactly the expected
namespace permits one Delete. Get's raw unknown membership grammar is never cleanup authority.
The stable submission JobID, canonical UOM SELF path and terminal JobID/path must agree;
contradictions or reused effective handles stop before polling/cleanup. The shared generic
client compatibility policy is unchanged. Own successful jobs are removed only after saving
their identity-consistent terminal results. Files have private permissions;
raw captures must remain private and outside the checkout.

After every attempt, including an apparently successful one, run the independent read-only witness:

```sh
uv run --no-sync python scripts/live_test_recovery.py \
  --source-packet "$PACKET" --packet-sha256 "$PACKET_SHA256" \
  --results "$PRIVATE_NEW_DIRECTORY/results.json"
uv run --no-sync python scripts/live_test_evidence.py "$PRIVATE_NEW_DIRECTORY/results.json"
```

Recovery requires a coherent completed group/phase/timestamp and exactly three ordered,
successful, identity-consistent, cleaned own-job records; a false partial flag alone proves
nothing. Scratch must be absent in both the purported original and independently read namespace.
Recovery submits or deletes no job and changes no hardware. It independently compares the
pinned namespace and complete member-profile baselines, and refuses partial runs or changed
packet bindings. A failed/unreadable witness is not clean. The source journal records the exact
revision anchored to the source checkout, the renderer-compatible `tree_clean` flag, packet
identities and harness digest. CLI failures return a sanitized summary without a native
traceback; raw failure details are retained only in an owned private capture journal. The evidence renderer's
allowlist excludes raw native fields; source capture does not create maturity observations or
substitute for a final deployed product test. No native run is authorized by these instructions.

## New-owned-fixture system-profile activation calibration

The `system-profile-activation-source` arm is a bounded source investigation, separate from
metadata-only capture and the product lifecycle. It is never included in `all`, `round2` or
any default arm. It creates exactly two new owned regular AIX/Linux fixtures, four contained
profiles (one baseline and one witness per fixture), and at most two scratch system profiles.
It attaches no disks, network, storage or physical IO. Each fixture has dedicated memory,
shared **capped** CPU, one virtual CPU, 0.05 processing units and at most 1024 MiB memory.
The aggregate ceilings are two virtual CPUs, 0.10 processing units and 2048 MiB memory.

Current investigation authority and the immutable target binding are private. All future campaign
hardware tests are restricted to the operator-selected isolated test context; previous-context
packets are historical evidence and cannot authorize another run. A separate explicit fixture
lifecycle/activation/stop/cleanup grant is required; source flags, documentation and successful
preflight do not provide permission. The existing reference-only grant cannot be reused.
No existing partition, profile, description, power state, ownership, storage or network is changed.
Failed jobs from previous investigations remain retained. The earlier metadata source capture
failed at its documented REST Delete request; separate cleanup restored its baseline. That failed
capture is not a passing native procedure or activation proof, and its consumed grant cannot be replayed.

The private mode 0600 effect packet has exactly `binding_json`, `grant`, `owner`, `caller_token`,
`negative_cases`, `tested_commit`, `tested_tree` and `baseline_sha256`. `binding_json` contains the
byte-exact separately reviewed restricted-target binding, whose digest is pinned in this source
arm. The configured profile/effective endpoint/port/user/owner must agree before authentication;
ambient host overrides are refused and the already validated port is made explicit to prevent
legacy port fallback. `tested_commit` and `tested_tree` must name the exact clean deployed checkout.
`owner` is its existing configured agent identity, never an ownership override.

Prepare the packet outside the checkout with `baseline_sha256: null` for the first read-only
preflight. It returns `results.json` containing `observed`. Bind the canonical SHA-256 of its
`partitions`, `namespace` and `system_auto_off` fields (using the repository source `digest` convention) into the
final packet's `baseline_sha256`, and independently review its exact bytes/digest/effects.
Re-run the same preflight with that final packet; changed baseline or capacity refuses effects.
Fresh private directories must not already exist:

```sh
uv run --no-sync python scripts/live_test_preflight.py \
  --group system-profile-activation-source --packet "$PACKET" \
  --packet-sha256 "$PACKET_SHA256" --output "$PRIVATE/preflight"
```

Preflight reads only the bound target's identity/state/capacity, partition/profile inventory and
system-profile namespace. It checks documented resource shape, available capacity, unique identities
and absent reserved names. Invalid, ambiguous or unreadable data refuses admission. It neither
creates a job nor infers that native role permissions allow execution.

Every mutation-facing observation requires explicit native
`AssociatedIPLConfiguration.PowerOffWhenLastLogicalPartitionIsShutdown=false`. True, missing or
invalid policy refuses effects: stopping the final fixture must not power off the managed system.
The arm never changes that system policy. A separately authorized operator policy decision and
source-backed preparation are required if the restricted target currently enables automatic power-off.
The admitted writer interval includes preserving this one system policy and the new fixture/profile/
scratch namespaces; it does not claim exclusivity over unrelated existing partitions or actors.

Only after focused offline faults, exact-candidate full verification and pinned hooks, independent
source/security review, isolated deployment and actual preflight have passed, and the orchestrator
has verified the concrete effect packet against the explicit grant:

```sh
uv run --no-sync python scripts/live_system_profile_activation_source.py capture \
  --packet "$PACKET" --packet-sha256 "$PACKET_SHA256" --output "$PRIVATE/capture" \
  --grant-packet-sha256 "$PACKET_SHA256" --exclusive-writer-window
```

Creation uses one preselected existing CLI transport with every resource field explicit; no
`all_resources=1`, retry or backend fallback. The initial ownership stamp applies only to the
just-created UUID. A missing/mismatched stamp stops all later writes. Every profile/power/delete
operation freshly verifies the same UUID/name/owner/caller, contained profile fingerprints,
resource ceilings and unrelated baseline through the existing ownership authorizer, unconditionally.
The source arm does not turn an ownership-enforcement setting into an execution grant.

Both complete-path members must be shut down before validation/activation. Memory changes from
512MiB baseline to 1024 MiB witness profiles; saved desired memory is never substituted for independent
current/runtime observations. Job terminal facts, `LastActivatedProfile`, associated-profile UUID,
CLI `curr_profile`, actual memory/CPU and power facts are captured separately. Consistent calibration
is **not** universal proof of requested-profile application or complete activation. Unknown or
contradictory facts stop all later effects, including teardown, and retain manual reconciliation;
no power-only classifier exists. Running fixtures require both actual memory observations; inactive
pre-activation fixtures may legitimately omit runtime memory.

`negative_cases: true` selects two closed optional source experiments: fixture B remains running,
fixture A is stopped, and an ordered B/A record requests their distinct baseline profiles. This
intentionally violates the normal shutdown prerequisite. The once-only no-continue case may fail,
skip or succeed; no outcome is predeclared partial activation. The distinct once-only continue case
runs only if independent observations show the first case left the exact original mixed baseline.
It is not an automatic retry. Both cases preserve raw diagnostics and leave partial-effect attribution
unproven pending analysis. Their actual native failed terminal statuses remain FAIL evidence rows
and a nonzero capture exit, even after independently proven baseline restoration. No resource exhaustion, shared IO or
missing-profile fault is introduced.

This source arm always reads system-profile membership through the existing audited fixed CLI
`lssyscfg -r sysprof -m <bound-system> -F name:lpar_ids:profile_names --header`.
At most four whole-inventory reads replace GetSystemProfiles jobs: after each scratch create and
before each scratch delete. Unique complete rows, ordered ID/profile pairs and current owned
UUID/name/ID/contained-profile bindings must agree with fresh observations. Unknown encodings,
extra diagnostics, stale IDs or incomplete associations stop later effects. Power/resource checks
remain phase appropriate; running and open firmware are distinct known powered states, with the
same actual memory/CPU checks. Starting and unknown/transitional states stop later writes.
Mixed/teardown reads and normal immediate-stop requests use that same stable subset; raw firmware
state is never rewritten as running or treated as guest-OS boot proof.

The finite journal retains each bounded raw read, its effect position and complete fresh observation;
recovery verifies the exact read sequence and associations. The maximum domain-job count is eight,
with no GetSystemProfiles or validation REST submissions or automatic fallback. Historical REST Get evidence with
ambiguous ErrorData and its retained job remain unresolved; this CLI experiment does not prove
product REST Get support or requested-profile activation. No product maturity follows from it.

Required source validation uses exactly one fixed CLI command:
`chsysstate -m <bound-system> -r sysprof -n <exact-scratch> --test` (no `-o` or continuation).
The existing transport must return native exit0 and no stderr marker; bounded stdout is retained
without an English success classifier. Fresh normal guards and independent facts must be unchanged
before/after. A single fixed-position command proof stores raw output, exact command and complete
phase observations/facts; recovery rechecks normal ownership/current identities/contained profiles,
original baseline, namespace, safe policy, inactive state and unique current IDs. Missing, duplicate,
reordered or contradictory proofs refuse CLEAN. Historical REST validation warnings and their retained
job remain unresolved; this source-only backend does not change product job status semantics.

Optional N2 requires N1 to leave the same known mixed baseline. Only a newly created fixture's
powered `Uptime.text` may increase: bounded nonnegative native long, unchanged attributes and every
other fact exact. Preserve raw observations and store N2's fresh admission facts; recovery checks
both monotonic links from N1 before to after to N2 before. A running/open-firmware state change
skips N2, while missing/malformed/decreased counters or unknown facts refuse progression. Original
member baselines and inactive validation proofs remain exact, including uptime. Saved powered
facts retain the same normal ownership/profile/resource checks as live observations.

A private atomic journal records intent before effects, created identities, complete finite request/
effect/job sequence and raw observations. Reused or inconsistent job handles, nonterminal outcome,
interruption, drift, unconfirmed ownership or unknown power stops writes and retains coordination.
Own successful jobs are removed only after saving strict identity-consistent terminal/code success;
failed jobs are permitted only at the exact optional negative stages and remain undeleted.
Every required job stage must have confirmed strict success and own-job removal. Teardown is limited to known-owned new fixtures after known outcomes:
freshly verify scratch associations before fixed CLI sysprof deletion, stop only the new fixtures,
then delete only their same authorized UUIDs. There is no exception-driven rollback or name-only
cleanup. A timeout is not cancellation or permission to release coordination.

Run independent **read-only** recovery on every outcome, including interruption or apparent success:

```sh
uv run --no-sync python scripts/live_test_recovery.py \
  --activation-source-packet "$PACKET" --packet-sha256 "$PACKET_SHA256" \
  --results "$PRIVATE/capture/results.json" --output "$PRIVATE/recovery"
uv run --no-sync python scripts/live_test_evidence.py "$PRIVATE/capture/results.json"
```

Recovery records fresh inventory even for an incomplete journal. CLEAN requires the packet-bound
original namespace/member baseline, absence of all fixtures and scratch names, and a coherent
completed finite effect/job/read-proof record; a forged partial flag cannot establish completion. It submits
or deletes no job and cannot upgrade a failed/unproven capture. It records full fresh inventory and
explicit policy safety even when current policy is unsafe; unsafe policy refuses CLEAN after the read. Raw packet/journals/schema and
member identifiers remain private; the standard evidence renderer stamps the tested commit and
exports only allowlisted structural fields. No native evidence or maturity promotion follows from
mocked-boundary tests, preparation or this document. Product scope-audit activation finding remains
open until source-backed analysis resolves it.

### VIOS AME source diagnostic

The separately registered `vios-ame-source` arm answers whether this target accepts
fresh inactive VIOS creation with dedicated memory and AME 0/1.10. It is source
research, not an ordinary product arm or maturity promotion. It references #1768
without completing its product criteria. No activation, LPAR phase, service VIOS
mutation, paging/pool change or separate ownership stamp is performed.

Use the closed schema and fixed budgets in the
[VIOS AME diagnostic spec](workflow/specs/2026-10-26-vios-ame-source-diagnostic-design.md). Root must
bind the exact clean deployed commit/tree/imported source hashes, Python 3.11.15,
effective named connection, target, two nonce-derived absent names, initial marker,
fixed resources and current private window. Source-client deployment evidence for
an earlier commit does not establish this arm's deployed identity.

Create a private mode-0700 window directory outside the checkout and a mode-0600 initial packet.
Set its `baseline_sha256` to `null` and record its raw SHA256. Run initial read-only preflight:

    uv run --no-sync python scripts/live_test_preflight.py --group vios-ame-source --packet "$initial_packet" --packet-sha256 "$initial_sha" --output "$window/preflight-initial"

Root reviews its protected baseline and session closeout, then creates the final
packet with that exact baseline digest and computes the new raw packet SHA256.
All other bindings stay identical. Run final read-only preflight:

    uv run --no-sync python scripts/live_test_preflight.py --group vios-ame-source --packet "$packet" --packet-sha256 "$packet_sha" --output "$window/preflight-final"

Only after root binds current source/ownership/deletion authority and exclusive
writer coordination, invoke the named arm once:

    uv run --no-sync python scripts/live_vios_ame_source.py --packet "$packet" --packet-sha256 "$packet_sha" --output "$window/capture" --grant-packet-sha256 "$packet_sha" --exclusive-writer-window --fresh-vios-delete-approved

Always run the registered read-only recovery, including after failure:

    uv run --no-sync python scripts/live_test_recovery.py --vios-ame-source-packet "$packet" --packet-sha256 "$packet_sha" --results "$window/capture/results.json" --output "$window/recover"

Every stage claims its window slot once. Do not remove receipts, repeat a stage,
refresh a baseline or alter a packet to obtain a clean result. If the window
expires before recovery, stop for root's new bounded observational authorization;
no expiry extension or cleanup authority is inferred. Missing capture evidence
is still observed as unknown, never reconstructed as successful history.

Review both results.json and session.json. Unknown native completion, marker or
foreign drift, checkpoint failure, budget exhaustion or uncertain logout leaves
an explicit held disposition. Recovery never deletes. Root must separately resolve
any exact-UUID residual; a matching name or marker alone grants no cleanup.
Preserve raw private files. The optional standard evidence renderer emits only
SOURCE ONLY labels and filtered outcomes, never product PASS or raw target data.
Acceptance shows configuration behavior for this firmware/input; it does not prove
guest compression. No source catalog or operation maturity changes automatically.

### Product system-profile lifecycle arm

The named `system-profiles` arm exercises the product CLI/MCP domain contract. It is
separate from the source-calibration arms and does not inherit their target or fixture
permissions. Use the repository live-testing procedure for applicable native hardware proofs.
A new scoped operator grant must name the selected system, every existing member/profile,
any ownership override, and any activation/resource effects before execution. Configuration
flags are assertions, not an HMC grant or a fence against independent writers.

Add these optional settings to the existing complete private live-test configuration:

```dotenv
LIVE_TEST_SYSTEM_PROFILE_MEMBERS_JSON=[{"partition":"<member-A>","profile":"<contained-profile-A>"},{"partition":"<member-B>","profile":"<contained-profile-B>"}]
LIVE_TEST_SYSTEM_PROFILE_WRITER_WINDOW=true
LIVE_TEST_SYSTEM_PROFILE_ACTIVATION_ACTION=none
LIVE_TEST_SYSTEM_PROFILE_CONTINUE_ON_ERROR=false
LIVE_TEST_SYSTEM_PROFILE_OWNERSHIP_OVERRIDE=false
```

The default metadata scenario creates two unpredictable system profiles, lists both through
the product reader, performs rename-only, replacement-only and combined updates, then deletes
only its two current names. Four candidate names must be absent before the first effect.
Every member follows normal ownership policy; missing evidence, collision, drift or an unknown
outcome stops later writes. The arm persists the exact pending stage before each effect through
the runner's existing private recovery sidecar. An unwritable checkpoint prevents dispatch.
It creates no partition, storage, network, ownership stamp or automatic power-off operation.

`validate` selects the fixed CLI test route. `activate` selects REST activation-only;
`validate-and-activate` selects one fixed combined CLI command. Activating variants require a
separate explicit power/resource grant and caller coordination through known terminal
reconciliation. A complete witness needs inactive members with absent/different prior profiles,
new matching CLI/last-activated/contained-profile identities, and coherent actual resources.
An already-matching baseline or an uncalibrated resource shape remains unknown. No universal
saved-field application or guest-boot proof is claimed. Unknown/failed activation leaves its
names and handles for manual reconciliation; there is no automatic retry, fallback or rollback.
Known activation effects remain separate from the immutable original baseline; recovery cannot
call a changed power/resource baseline clean. Native jobs are retained, including failures.

After exact deployed HEAD/import/locked-input checks and a new scoped grant, use a fresh private
results path outside the checkout:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group system-profiles
uv run --no-sync python scripts/live_system_profiles.py --results-file "$PRIVATE/test-results-system-profiles.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$PRIVATE/test-results-system-profiles.json"
uv run --no-sync python scripts/live_test_evidence.py "$PRIVATE/test-results-system-profiles.json"
```

Preflight performs read-only complete inventory/member/profile/ownership admission. Its
`--skip-hardware` variant establishes configuration only. Independent recovery always rereads
current state and requires both original-baseline equality and the complete finite terminal
sequence. Missing stages, retained residue, partial execution or unreadable evidence are not
CLEAN. Run it after every outcome, including interruption. Preserve raw results privately;
only the standard evidence renderer filters them for public use. Product native proof has not
run merely because the offline arm tests or historical source calibration passed.

### Saved partition-profile lifecycle (#1724)

The separately named `partition-profiles` arm uses one explicitly prepared,
inactive, normally owned disposable partition. It never creates or activates a
partition. Configure an empty system-profile inventory, disabled profile sync,
and a memory value within the default profile's minimum/maximum range. Coordinate
partition, saved-profile and system-profile writers for the entire run. Protected
partitions and an occupied scratch/recovery namespace are refused.

Set both `LIVE_TEST_ENV_HMC_RELEASE` and `LIVE_TEST_ENV_HARDWARE_FAMILY`
in the private live settings file before preflight. ST46 requires these settings
to record observations. Standalone runs may leave `HMC_SCHEMA_VERSION` unset.
If set, use the `V<n>_<n>[_<n>...]` form. Release windows require that value.

```dotenv
LIVE_TEST_PARTITION_PROFILE_TARGET=<disposable-partition-name-or-uuid>
LIVE_TEST_PARTITION_PROFILE_KIND=LogicalPartition
LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW=true
LIVE_TEST_PARTITION_PROFILE_MEMORY_MIB=512
```

Use `VirtualIOServer` only for an explicitly authorized inactive disposable VIOS.
Confirm the deployed server matches the branch commit and the configured target
before requesting run authority. Configuration and preflight grant no hardware
permission. After authorization, use these exact named entry points:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group partition-profiles
uv run --no-sync python scripts/live_profiles.py --partition-lifecycle
uv run --no-sync python scripts/live_test_recovery.py --results test-results-partition-profiles.json
uv run --no-sync python scripts/live_test_evidence.py test-results-partition-profiles.json
```

The finite sequence lists and reads profiles, saves current configuration into a
new random scratch profile, patches its desired memory, makes a retained recovery
copy and force-saves current configuration, selects the scratch default, restores
the original default, then deletes the two unprotected scratch profiles. This is
seven product mutations and eight native writes. A durable private checkpoint
precedes every product mutation. The independent recovery entry point performs
only reads: it rechecks original profile identities, ETags and complete documents,
current/default/sync identity, scratch absence and all four terminal native jobs.

Any uncertainty stops later effects and suppresses successful observations. The
results retain known scratch/recovery identities and pending intent; no automatic
retry, rollback or uncertain cleanup occurs. An operator must reconcile retained
profiles and default selection before using guarded product deletion. Independent
recovery refuses `CLEAN` for a partial sequence even if profiles appear absent.
Keep raw results private and generate public evidence through the evidence script.
This implementation has no new native execution evidence yet.

## Disposable saved-profile contract experiment (#1724)

`partition-profile-contract` is an opt-in diagnostic arm (subtask 45), excluded from
`all` and `round2`. It creates one inactive AIX/Linux partition, stamps normal ownership,
updates its base saved profile from 512 to 768 MiB, makes two successive REST profile
copies, updates the second copy to 1024 MiB, and deletes the known owned inactive
partition with its profiles. It never activates a partition, changes a default profile,
invokes force-save, or writes VIOS/storage/network/system-profile configuration.

This arm tests a finite sparse shape: 512/512/1024 MiB, one capped shared virtual CPU,
0.05 minimum/desired/maximum processing units, two virtual slots, no adapters, and at
most three profiles. It refuses a different release than V10R3 SP1060 build2408210051,
insufficient capacity, an unaligned memory block, a system-profile entry, an unsafe
stay-on policy, or existing residue under its reserved `hmcpctl-live-prof-` prefix.
The original partition/profile/policy baseline must remain equal; only the already
observed monotonic top-level runtime Uptime advance is exempted.

A private, operator-reviewed packet binds the exact target/account/owner and deployed
revision. Store it as a mode-0600 regular file in an owned mode-0700 directory outside
the checkout. The same directory, named by `window_dir`, holds once-only admission,
intent, raw non-authentication responses and recovery receipts. Error bodies are not
retained because the HMC can echo authentication headers in them. The packet has exactly
these fields; substitute the real authorized values privately:

```json
{
  "authorized": true,
  "host": "hmc.example.test",
  "port": 12443,
  "user": "example-account",
  "agent_id": "example-agent",
  "system_uuid": "11111111-1111-4111-8111-111111111111",
  "system_name": "sys-R1",
  "mtms": "9009-42A*REDACTED-SERIAL",
  "expected_build": "2408210051",
  "tested_commit": "<full verified git HEAD>",
  "tested_tree": "<full verified git HEAD^{tree}>",
  "fixture": "hmcpctl-live-prof-a1b2c3d4",
  "base": "q1724-base",
  "copies": ["q1724-copy-a", "q1724-copy-b"],
  "caller": "q1724-a1b2c3d4",
  "window_dir": "/private/authorized-profile-window"
}
```

The effective HMC configuration must match the packet before authentication. Imported
package source, clean deployed HEAD and tree must match the reviewed candidate. A packet
is an execution binding for an already granted window; setting `authorized` is not a
substitute for operator approval. No packet, target or candidate may be substituted
within an attempt. Set these optional keys in the ignored `.env` beside the runner's
normal required settings:

```dotenv
LIVE_TEST_PARTITION_PROFILE_CONTRACT_PACKET=/private/authorized-profile-window/packet.json
LIVE_TEST_PARTITION_PROFILE_CONTRACT_SHA256=<SHA256 of the exact packet bytes>
```

Run from that verified checkout, with `PROFILE_WINDOW` naming the same existing private
directory and `PROFILE_RESULTS` a fresh path there. The native admission receipt is
once-only and the arm must start within 60 seconds of its beginning:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group partition-profile-contract
uv run --no-sync python scripts/live_partition_profile_contract.py --results-file "$PROFILE_RESULTS"
uv run --no-sync python scripts/live_test_recovery.py --results "$PROFILE_RESULTS"
uv run --no-sync python scripts/live_test_evidence.py "$PROFILE_RESULTS"
```

An external operator/controller must run recovery after the arm has terminated even
when its command failed or timed out; do not condition recovery on a zero arm exit.
The ten-minute total window allocates at most seven minutes to admission plus the arm,
two minutes to independent recovery, and one minute to orchestration. The transport
upper bound is 192, including authentication and SSH: admission plus the arm share 160,
with 32 reserved for recovery. Namespace-read reservations can overcount a failed call,
never undercount it. Logout slots are reserved. There is no retry, automatic resume,
exception rollback or profile-capacity fallback. Phase deadlines use the same host's monotonic
clock and reserve ten seconds for own-session logout. Expiry closes local resources without
starting another HMC request and reports session cleanup unconfirmed.

The runner persists its partial recovery dispatch document before the arm can write. An
external termination can therefore leave a readable packet/journal recovery route; pending
mutation intent still prevents CLEAN even when an independent read sees no fixture.

Each attempted write gets a durable intent first. Lost replies, missing identities,
stale trees/ETags, foreign ownership or uncertain membership retain the fixture and
handles. A captured known configuration difference stops the copy chain; cleanup may
run only with settled effects, fresh exact fixture state, normal ownership and the
unchanged original baseline. Independent recovery always rereads the original baseline
and fixture absence, and cannot turn a lost mutation reply into a known success.

The first memory patch records HMC-added optional fields explicitly before freezing
its returned state as the copy experiment's baseline. Absent, zero and false are never
made equivalent. Read-only `ManualEntitledModeEnabled` is preserved in comparison.
Results distinguish strict whole-UOM equality from a diagnostic configuration comparison
that separately lists root name, SettingID and metadata deltas. Complete raw structural
differences remain private. Neither diagnostic equality nor clean cleanup admits a
production recovery copy, establishes VIOS/adapter/force-save behavior, or promotes a
capability's maturity. Use the filtered evidence generator for public summaries.


## IBM i partition reporting (C02, opt-in subtask 48)

The `lpar-reporting` arm explicitly requests `LparPhysicalIO(console_slot="hmc")`
through the landed typed creation prerequisite and creates one owned, inactive
OS400 scratch partition. It reads its four creation reporting fields, performs eight fixed update calls,
and deletes it without activation, power changes or profile mutation. It uses
2 GiB desired memory and 0.5 shared processing units (the lpar-config resource
fixture). IBM i support/eligibility and available resources must be established
by the operator on the selected system before the exclusive bounded window;
configuration preflight alone does not prove IBM i eligibility. Do not substitute
another partition if creation or readback is refused.

Deploy the exact candidate into a separate checkout, run `just setup`, compare
`git rev-parse HEAD` with the candidate SHA and confirm `hmcpctl.__file__` resolves
inside that checkout. Keep credentials private and do not write through a shared
`.env` symlink. Then execute only this named arm:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-reporting
uv run --no-sync python scripts/live_test_runner.py --group lpar-reporting
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-reporting.json
```

Recovery is required after success or failure. The arm independently compares
partition names and free memory/processing units before and after; teardown
requires its caller token and inactive state and refuses an active/foreign
fixture without a power call. Maximum effects are one create, eight update
attempts and one delete, with existing finite SSH/RPC/job timeouts and no write
retry. IPL a/b/a, restricted-I/O true/false, electronic-reporting true/false and
work-group `none` are configuration probes, not guest-runtime or IPL evidence.
No fabricated numeric EWLM ID is used. Record firmware/state rejections and
unavailable readback honestly. Generate public evidence using
`scripts/live_test_evidence.py`; raw result documents remain private. POWER9
execution does not establish POWER10/POWER11 hardware coverage.

## LPAR reconfigure persistence (arm 70)

The opt-in `lpar-reconfigure` arm proves `hmc_reconfigure_lpar`'s persistence contract (ADRs
0314, 0322 and 0325) on one owned scratch partition, using lpar-config's fixture, prefix and
teardown. It also uses one `lprcf<8 hex>` 1 GiB disk in the configured
`LIVE_TEST_VDISK_VOLUME_GROUP_NAME`, which one VIOS must list with at least 1 GiB free. In
order:

1. Inactive, a `disks.add` of the run disk must read back `profile`, and the partition's
   profile (other than the `hmcprec-` recovery copy the force-save keeps) must list a vSCSI
   client adapter.
2. Inactive, `{memory_mib: 3072, processors: 2}` must read back `profile`.
3. A rename to `<name>-r` must complete.
4. A profile activation to SMS must show current memory 3072 MiB and 2 virtual processors.
   The running partition must hold a vSCSI client adapter, and the run disk's mapping must
   still be there.
5. At SMS (`open firmware`, RMC inactive), `{memory_mib: 2560, processors: 1}` must read back
   `pending_activation`; the profile must hold it and the running partition must not.
6. After an immediate power off and a second profile activation, current memory must be
   2560 MiB, virtual processors 1, and the name still `<name>-r`.
7. After a further power off, a `disks.detach` must remove the run disk's mapping and leave
   the disk in its group.
8. Still inactive, a `networks.add` on `LIVE_TEST_PROVISION_VLAN_ID` must read back `profile`,
   and the profile must list the new adapter's slot in `virtual_eth_adapters`.
9. A third profile activation to SMS must show that slot in the running partition.
10. After a power off, a `networks.remove` of the adapter's MAC must read back `profile`, and
    the profile must no longer list the slot.

Live DLPAR is recorded as SKIP: it is not authorized on the boundary partition (operator,
2026-11-02), and a scratch partition never reaches RMC active. A failed step ends the scenario;
open operations are abandoned, the partition is powered off and the guarded inactive-only
deletion and independent resource comparison follow even after failure; deleting the partition
removes any client network adapter the run left. Teardown detaches any
mapping the run disk still has and deletes the disk. Each VIOS server adapter the mapping
created and the run left is recorded as a manual step with its `chhwres` command. Recovery
reports a stranded `lprcf` volume, a mapping it backs, and a server adapter serving a
`hmcpctl-live-lpar-` partition.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-reconfigure
uv run --no-sync python scripts/live_lpar_reconfigure.py
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-reconfigure.json
```

Always run recovery, including after apparent success. Generate public evidence with
`scripts/live_test_evidence.py`; keep raw results private. Shared processors only; dedicated
processors, bound widening and `allow_disruption` remain unrun on hardware.

## Inactive vTPM configuration (arm 51)

The opt-in `lpar-vtpm` arm creates one inactive AIX/Linux scratch partition with
confirmed ownership stamping and vTPM explicitly disabled. It reads the selected
system's advertised versions/encryption levels, preferring 1.2; otherwise it uses
2.0 with an advertised encryption level. Missing or unsupported advertisements
skip before creation. The creation owner also checks the system's positive
capability and compatibility before submitting a write.

Successful creation identity, ownership and independent disabled readback are
prerequisites for one explicit enable with the advertised version/encryption.
The update must report `verified`; another independent read must equal its full
observed settings before the arm records a passing update. Any uncertain or
mismatched outcome fails that assertion and stops further work. There is no
activation, profile application, key management, automatic retry or corrective
reset. Guarded inactive-only deletion and an independent resource comparison
follow even after failure.

Disabling an enabled instance still requires separate data-loss acknowledgement;
it can destroy keys and stored TPM data. An observed 1.2 disable at commit
`449f3fea09f32fb989f926787581ce1ae0634865` applied the requested false value but
cleared the omitted version. The API reported preservation `mismatch`, and that
run's two FAIL rows remain failed evidence with clean recovery. Acknowledgement
does not waive preservation equality. The positive arm starts disabled so that
the version/encryption added by enablement are explicit requested fields.

Use an explicitly authorized, exclusive hardware window and deploy its exact
candidate commit before these commands. The runner configuration and scratch
resource requirements above apply. A stranded shared scratch prefix blocks the
arm until recovery is resolved.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-vtpm
uv run --no-sync python scripts/live_lpar_vtpm.py
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-vtpm.json
```

Always run recovery, including after apparent success. Generate public evidence
with `scripts/live_test_evidence.py`; keep raw results private. The selected
version/encryption is the only variant exercised. VIOS creation/update, other
versions/encryption levels, guest boot, TPM objects and migration remain unrun;
a passing configuration readback does not establish those behaviors. Registration
of the arm adds no packaged maturity credit.


## vSCSI client record at creation (arm 74)

The opt-in `lpar-vscsi-client` arm (`st74-lpar-vscsi-client`, ADR 0376) lists the selected
system's VIOS partitions and creates one inactive OS400 scratch partition with an explicit
HMC console, `max_virtual_slots=10` and one vSCSI client record: local slot 2, naming the
first listed VIOS by partition ID, remote slot one below that VIOS's maximum. Slot 2 is also
the load source and alternate restart device (ADR 0382). With no VIOS it records a failure
before any create. It requires confirmed ownership, a `virtual_scsi_adapters` step of `ok`
whose record for slot 2 is verified with both roles bound, a `physical_io` step of `ok`, and
the result's statements that no VIOS server adapter or mapping was created
and that pairing is unproven. It applies the created profile and records the apply step's
status as observed, because applying a client whose server slot is absent is uncaptured.

The arm never writes the VIOS, maps a disk, activates the partition or retries. Guarded
inactive-only deletion and an independent resource comparison follow on every outcome.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-vscsi-client
uv run --no-sync python scripts/live_test_runner.py --group lpar-vscsi-client \
  --results-file "$WINDOW_PRIVATE/results.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$WINDOW_PRIVATE/results.json"
```

Always run recovery, including after apparent success. Generate public evidence with
`scripts/live_test_evidence.py`; keep raw results private. A pass proves the saved client
record only, not a paired server adapter, a usable disk or IBM i installation.

## Native partition memory quantities (D01, opt-in subtask 50)

The `lpar-memory-quantities` arm creates one inactive AIX/Linux fixture with
1024/2048/4096 MiB minimum/current-target/maximum memory and 0.1/0.5/1.0 shared
processing units. Creation requires its unique ownership token and suppresses
profile application. If independent current bounds are all zero, the arm checks
contained UUID, name, type, inactive state and token, authorizes the owned target,
rechecks that evidence and applies its default profile once using the existing
transport. Positive current bounds need no apply; mixed, missing or malformed
bounds stop. A post-apply read must establish positive initialized current bounds.
This is fixture setup, not evidence that desired/profile memory equals current memory.

The sequence attempts removal of one system region while remaining at or above the
current minimum, verifies a zero-add no-op and refuses an over-maximum add. Each result
requires separate current min/current/max readback. The reference explicitly describes
shutdown removal and its below-minimum coupled reset. Ordinary removal above minimum
is a test hypothesis for this environment, not an acceptance guarantee: native refusal
fails the arm and stops the sequence. There is one possible native quantity write and
no replay, force, below-minimum/full removal, activation or guest operation.
The caller-token check and normal owning operation guard every quantity call; cleanup
only deletes the matching-token inactive fixture and independently checks absence and
restored names/free resources. These reads cannot atomically fence another administrator.
Use an exclusive approved window and stop on uncertainty.

Run from the deployed repository at the exact candidate commit. Set `RUN_DIR` to an
already-created private directory **outside every repository**, mode 0700, and use
`umask 077`. The named wrapper forwards the runner's existing output option so raw
results and observations remain external while Git provenance resolves from repo CWD:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-memory-quantities
uv run --no-sync python scripts/live_lpar_memory_quantities.py --results-file "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_evidence.py "$RUN_DIR/results.json"
```

Redirect each command's stdout/stderr into that private directory in the window
controller. Run recovery **even when the arm fails or appears successful**, and keep
independent before/after baseline evidence. The authorized controller must bound
requests, SSH commands, deadlines and its own logout/reaping; preflight output alone
is not hardware authorization. Generate public matrices only through the evidence
script, scan the complete output for private identifiers, and retain its exact commit.
Do not hand-stamp missing provenance or publish raw results. Arm50 never proves AMS,
automatic/numeric entitlement, active RMC, IBM i or forced restart; those remain unrun
unless separately authorized and exercised. At candidate `5f1317cb`, the first native
positive inactive set returned `HSCL7016 The partition must be running to perform this
operation.` Current memory remained unchanged; the arm failed, owned cleanup passed,
and independent before/after baselines matched. That attempt did not exercise add,
remove, no-op or over-maximum refusal. It is not a passing quantity matrix.

### Positive add/set validation — unrun

The inactive wrapper does not dispatch positive add/set. Those operation contexts remain
implemented and require their own approved candidate-bound window on an eligible owned
running AIX/Linux/VIOS partition with active RMC and reported dynamic-memory capability.
A separately authorized forced/no-RMC path may use explicit `--force`; a successful
current readback then does not establish guest effect, and the documented operating-system
restart remains necessary. Do not activate a fixture, supply force, switch targets or
replace a failed attempt automatically to satisfy this procedure.

For an authorized running fixture, independently record current min/current/max,
runtime memory and region size, and require at least two regions of maximum/capacity
headroom. Through the existing `lpars memory` command or `hmc_dlpar_mem` change input,
set the total to current plus one region, add one region, then remove two regions.
Independently verify each expected current value and, for an ordinary running operation,
runtime convergence before advancing. Preserve ownership/containment checks, no replay,
per-call/window bounds and independent before/after evidence. Any partial, rejected or
unverified outcome stops the sequence for the approved recovery procedure. This is a
validation procedure, not a second implemented live wrapper or an authorization to run it.

## Native two-partition memory move (D02, opt-in subtask 54)

The `lpar-memory-move` arm uses two preexisting owned AIX/Linux partitions that
are running with active RMC and dedicated memory. The authorized controller selects
the exact candidate commit and fixtures, assigns `LIVE_TEST_LPAR_NAME` and
`LIVE_TEST_SCRATCH_LPAR_NAME`, and approves an exclusive window without DPO and
its deadline. Both fixtures must report dynamic-memory capability, disabled or
suspended profile sync, matching current/runtime memory, and one region of source
minimum and destination maximum headroom. No setup creates or activates guests.

The bounded sequence moves one region forward and independently verifies both peers.
The forward result must also report PASS, workflow_completed true, outcome applied
and an explicitly present null submission_error. Only then does the arm freshly check
identity, ownership, state and quantities before the separate reverse operation.
Before either effect, the arm durably checkpoints its private intent and observations.
There are at most two effects. Any partial, unknown or changed baseline stops writes
and leaves both fixtures in place for the controller's
separate recovery decision. Neither fixture is deleted, and recovery reads only.

Verify deployed HEAD equals the selected candidate. Set `RUN_DIR` to an existing
mode-0700 directory outside every repository, use `umask 077`, and capture each
command's stdout/stderr there. The named wrapper rejects reused output and exposed
or repository destinations. Run with bounded controller-session and transport
deadlines and mandatory logout/reaping. Run recovery after every attempted arm,
including a failed or apparently successful run:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-memory-move
uv run --no-sync python scripts/live_lpar_memory_move.py --results-file "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_evidence.py "$RUN_DIR/results.json"
```

Read-only recovery requires the same clean candidate revision and HMC destination.
CLEAN requires run.partial explicitly false and the ordered original baseline,
forward intent and successful observation, reverse intent and successful observation,
and final original-baseline confirmation. Both results must contain explicit null
submission_error, workflow_completed true and outcome applied. Directions, one-region
quantities, before-states and independent observations must agree with the original
fixtures and remain within their original bounds. Fresh reads must also confirm both
original memory baselines and system resources. Matching current baselines alone
cannot clear a partial, incomplete,
refused or pre-effect run: recovery exits 2/unconfirmed, including for missing,
duplicate, reordered or mismatched proof. Readable valid baselines still receive fresh
read-only witnesses. No recovery write, retry or replay is attempted. Force, inactive,
IBM i and VIOS variants remain unrun; this proof arm does not narrow their product support.
Generate public evidence only through the evidence script, redact the complete
matrix and retain its commit binding. Raw results remain private. A skipped or
failed arm supplies no positive evidence and makes no maturity promotion.

## Native GZIP accelerator QoS (opt-in subtask 64)

The `lpar-accelerator-qos` group dispatches only ST64, scenario
`st64-lpar-accelerator-qos`, and is excluded from default/all execution.
The root controller must bind the deployed clean candidate equal to HEAD, HMC
destination, existing owned target, exact request, protected inventory, two
separate effect intents and bounded execution window before running it. This
procedure neither provisions fixtures nor authorizes a live window.

In the authoritative local configuration file, select `LIVE_TEST_SYSTEM_NAME`,
`LIVE_TEST_LPAR_NAME`, `LIVE_TEST_PROTECTED_LPAR_NAMES` and the optional setting
`LIVE_TEST_ACCELERATOR_QOS_REQUEST_JSON`. For example, with anonymous fixture
names `sys-R1` and `partition-R1`:

```dotenv
LIVE_TEST_ACCELERATOR_QOS_REQUEST_JSON='{"qos":3,"wait_minutes":0,"detail_level":4,"force":false}'
```

No QoS is inferred. Missing requests, default/blank fixtures, protected targets
and malformed or unknown request fields refuse before connection. Ambient exports
do not supply this setting. Older unrelated saved runs decode the absent setting
as empty and remain readable; the named arm refuses that empty request.
Preflight reports the target, exact request and intended set plus separate
original-baseline restoration. Configuration acceptance never asserts mutation
eligibility.

The arm independently resolves containment, kind, UUID, numeric partition ID,
the actual matching ownership stamp, protection, accelerator capability, state
and RMC. Native current/pending quantities must be equal, numeric and different
from the requested QoS. It records immutable original REST identity, native
partition/system rows, request and source commit. Before each setter it repeats
admission and expected partition quantities, checks the same clean candidate,
records the exact intent and successfully checkpoints it.

There are at most two MCP effects: the explicit forward request and the
separately authorized restore request, which changes only QoS to the immutable
original quantity while retaining wait/detail/force. Each must return PASS,
submission `completed`, an explicit null `submission_error`,
`workflow_completed=true`, and outcome `observed`; an independent transport's
fixed GZIP numeric-ID native read must show both quantities equal to the request.
Refusal, uncertainty, drift, read or checkpoint failure stops further writes.
There is no retry, compensating set, activation, restart, profile write or deletion.
Final cleanup requires original partition identity/current/pending and the
original native system baseline. Current/pending evidence establishes neither
effective guest runtime nor profile persistence. The exercised partition
type/state/force are recorded; every other context remains unrun.

Root provisions an existing mode-0700 `RUN_DIR` outside repositories and binds
the deadlines and controller/transport cleanup. The wrapper accepts only
`--results-file`, rejects reused results/observations and unsafe destinations,
and applies umask 077 while dispatching. Capture each command's stdout/stderr
privately. Run recovery after every attempted arm, including apparent success:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-accelerator-qos
uv run --no-sync python scripts/live_lpar_accelerator_qos.py --results-file "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_evidence.py "$RUN_DIR/results.json"
```

Read-only recovery requires the same clean commit and HMC destination, exact
group/ST64, one original baseline, `run.partial=false` and the ordered successful
baseline, forward-intent, forward-observed, restore-intent, restore-observed,
final-baseline sequence. Both intents and independently observed outcomes must
match. Fresh identity and partition/system reads must equal the original
baselines. Missing, duplicate, reordered, malformed, partial or refused proof
exits 2/unconfirmed even when current quantities equal baseline. Bounded fresh
read witnesses are observations in private captured stdout, never permission to
repair incomplete history; the original checkpoint bytes remain unchanged.
Recovery has no resource-write path. Generate public evidence only through the
filtered evidence generator at the exact tested commit; never publish raw results.
Offline tests and source reading supply no live evidence or maturity promotion.

## Native two-partition processor move (D06, opt-in subtask 61)

The `lpar-processor-move` arm requires two existing owned, unprotected AIX/Linux
partitions running with active RMC, shared processors and dedicated memory.
The controller selects the exact candidate and fixtures using `LIVE_TEST_LPAR_NAME`
and `LIVE_TEST_SCRATCH_LPAR_NAME`, and authorizes an exclusive window without DPO
and bounded controller/transport deadlines. Both fixtures need reported dynamic CPU
capability, disabled/suspended profile sync, matching full native/REST current and
runtime baselines, and 0.10-unit source-floor/destination-ceiling headroom.
This arm creates, activates and deletes nothing; it performs no force or profile setup.

The arm checkpoints both complete CPU/memory/profile and independent system baselines,
then a forward 0.10-entitlement intent. It calls `hmc_move_lpar_processors` once and
independently observes both peers. Only complete matching endpoint results with
PASS, applied, workflow_completed true and explicitly null submission errors permit
fresh admission and a separately checkpointed reverse 0.10-unit transfer.
It persists each observation before permitting the next effect. Partial, uncertain,
missing or failed evidence stops writes; no automatic replay or rollback follows.
There are at most two effects. Both original full baselines must be restored.

Verify that the deployed clean HEAD matches the selected candidate. Set `RUN_DIR`
to an existing mode-0700 directory outside all repositories, use `umask 077`, and
capture command output there. The wrapper requires a new results destination and
refuses exposed/repository directories or existing result/observation files.
Run the named preflight first, then the arm, and recovery after every attempted arm,
including failed and apparently successful attempts. Retain logout/reaping evidence.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-processor-move
uv run --no-sync python scripts/live_lpar_processor_move.py --results-file "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_evidence.py "$RUN_DIR/results.json"
```

Recovery reads only. CLEAN requires the same clean candidate and HMC destination,
complete canonical baseline/forward-intent/forward-observation/reverse-intent/
reverse-observation/final-baseline proof, and fresh independent equality with both
original snapshots and system resources. A matching current state cannot replace
missing saved proof; complete saved proof cannot replace fresh equality.
Incomplete or malformed records remain unconfirmed, including pre-effect stops.
Processor quantities use exact two-place strings in the journal; floats, exponent
spellings and missing runtime quantities cannot attest cleanup.

Product support includes all four documented processor-mode pairs, with mode-specific
count/entitlement inputs. Mixed-mode shared vCPUs are observed and bounded without an
invented count delta. This live arm exercises only running shared/shared AIX/Linux
without force. It supplies no dedicated, mixed-mode, inactive, forced, IBM i or VIOS
hardware claim. Skips and failures produce no positive maturity evidence. Generate
public evidence through the evidence script, retain its commit binding and redact
its complete output; raw result documents stay private.

## Inactive partition security policy (arm 52)

The opt-in `lpar-security-policy` arm requires a positive selected-system secure
boot capability and an independent resource baseline with no stranded shared
scratch prefix. It creates one owned inactive AIX/Linux fixture with explicit
`secure_boot=0`, using 2 GiB desired memory and 0.5 shared processing units.
Confirmed creation identity, ownership stamp, successful policy workflow step
and independent inactive readback precede one explicit `secure_boot=1` update.
The update must verify pending 1, preserve separately observed current secure
boot and every observable omitted setting, and match another independent read.
Missing current readback, uncertain writes and mismatches remain failures; there
is no retry or corrective write.

Use a separately authorized exclusive window and deploy the exact reviewed
candidate, verifying both HEAD and imported package source before these commands:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-security-policy
uv run --no-sync python scripts/live_lpar_security_policy.py
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-security-policy.json
```

Always run recovery after success or failure. Maximum effects are one creation,
one policy update attempt and one guarded inactive-only deletion. Existing
containment, identity, authorization, ownership and capability reads remain
required; the operation's two policy snapshots are not a total transport cap.
A concrete execution packet must count all physical requests, including session
establishment/logout, independent reads, cleanup and recovery, and retain the
existing finite transport/job timeouts. Cleanup uses the exact fixture identity
and caller token; an active or foreign fixture is retained without a power call.
Independent before/after partition and free-resource comparison and recovery
absence confirmation are required.

There are no keystore, dynamic-key, bypass, activation, profile or key-management
effects. Configuration readback proves no guest boot or runtime enforcement.
Capability-false, other secure-boot values, VIOS, OS400/Power11, irreversible
enables and keystore variants remain unrun. Mocks and scenario registration add
no maturity evidence. Generate public summaries only with
`scripts/live_test_evidence.py`; raw result documents remain private.


## Hardware memory access at creation (C10, opt-in arm 55)

LPAR and VIOS creation expose optional strict booleans `hardware_mem_encryption`
and `hardware_mem_expansion` through their existing CLI/MCP adapters. CLI options
are `--hardware-mem-encryption` / `--no-hardware-mem-encryption` and
`--hardware-mem-expansion` / `--no-hardware-mem-expansion`. Omission preserves
existing defaults; explicit false selects native 0. These are fixed creation-only
attributes, with no update operation or implicit expansion-factor change.

Each supplied field requires its positive selected-system capability advertisement.
Admission also requires observed `IsClassicHMCManagement=true`,
`IsHMCPowerVMManagementController=false` and `IsPowerVMManagementController=false`
on that same system. This tuple bounds admission to an observed native creation
configuration; it is not a general controller-mode classifier or a release floor.
Unknown or other tuples refuse before submission. Existing authorization, ownership,
resource and partition-environment restrictions still apply.

The named `lpar-hardware-memory` arm creates exactly one inactive owned AIX/Linux
fixture with both flags true and profile application disabled. Independent contained
identity, caller-token and inactive-state checks precede comparison of
`PartitionMemoryConfiguration/MemoryEncryptionHardwareAccessEnabled` and
`MemoryExpansionHardwareAccessEnabled` with the requested values. Missing, malformed,
mismatched or unavailable readback fails the proof. These optional read-only REST
fields establish access availability only: they do not identify desired/current
settings, guest encryption, physical-memory protection or active memory expansion.

Use a separately authorized exclusive window and deploy its exact candidate commit.
Verify deployed HEAD and imported package source before running these commands as
separate invocations; neither configuration nor preflight authorizes hardware writes:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-hardware-memory
uv run --no-sync python scripts/live_lpar_hardware_memory.py
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-hardware-memory.json
```

The wrapper accepts no `--results-file` option. Keep its default run files private
and run recovery after every attempt, including failure or apparent success. A
failed returned ownership-stamp flag blocks access proof; existing shared cleanup
may still delete only after its own fresh matching-token and inactive-state proof.
Unknown, foreign or active residue stays for manual inspection. There is no
activation, profile application, VIOS mutation, second create or automatic retry.
Require independent before/after partition and free-resource equality plus recovery
absence confirmation before treating cleanup as successful.

Scenario `st55-lpar-hardware-memory-creation` is evidence only after an actual
authorized candidate-bound run. Generate public evidence through
`scripts/live_test_evidence.py`, retain its exact commit and scan the complete
filtered output before publication; never publish raw results. Implementation,
offline tests, source observations and scenario registration add no positive native
proof. False/mixed combinations, VIOS and other environments remain unrun until
separately authorized windows; their product acceptance criteria remain in scope.

### Creation memory layout (C06, opt-in arm 58)

Group `creation-memory-layout` is excluded from default and `all`. It runs only
the fixed fresh AIX/Linux then fresh VIOS matrix described in the
[creation memory procedure](workflow/lpar-memory-layout-live-procedure.md).
The local `.env` keys `LIVE_TEST_CREATION_MEMORY_LAYOUT_HPT_RATIO` and
`LIVE_TEST_CREATION_MEMORY_LAYOUT_PPT_RATIO` default empty. The separate
`LIVE_TEST_CREATION_MEMORY_LAYOUT_FRESH_VIOS_DELETE_AUTHORIZED` defaults false.
These unarmed defaults skip before effects; ambient exports cannot arm it.
Actual selected-system ratio advertisements still gate product creation.

Maximum effects are two creates, one LPAR stamp and two deletes, sequentially.
The LPAR requests count0/0/0, the supplied ratios and Decimal0 reservation, with
profile application disabled; the VIOS requests ratios only. Both use explicit
2GiB desired memory/0.5shared units. No role/hardware/pool/storage/activation or
existing-VIOS changes occur. Require current separate conditional fresh-VIOS
UUID deletion authority and existing destructive tool policy, independent
containment/name/type/inactive checks and baseline exclusion. Name rediscovery
after an incomplete create is diagnostic only, never adoption or deletion.

After a separate exclusive root allocation and exact candidate/import attestation,
use the following invocations. Set `$PRIVATE` to a canonical absolute path to an
existing mode 0700 directory you own outside any Git checkout. Both the result
and observation paths must be fresh.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group creation-memory-layout
uv run --no-sync python scripts/live_creation_memory_layout.py --results-file "$PRIVATE/test-results-creation-memory-layout.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$PRIVATE/test-results-creation-memory-layout.json"
uv run --no-sync python scripts/live_test_evidence.py "$PRIVATE/test-results-creation-memory-layout.json"
```

Recovery is always read-only and mandatory even after apparent success. A complete
unarmed pre-effect ST58 record reports `SKIPPED` / no fixture work with exit0;
it supplies no baseline, configured-value or runtime proof. Partial, missing,
malformed or contradictory evidence still refuses confirmation. The
closed journal checkpoints before mutation; interrupted intent/baseline drift
requires root reconciliation. Prior ST58 witnesses never restore or authorize
cleanup. No retry, power fallback or new fixture follows uncertainty. Logical
counts do not establish physical feasibility: a baseline pair can already cost
42SSH. Root must compose finite requests/timeouts, absolute deadlines and
session/reaping reserve before granting a window. No40SSH feasibility is claimed.
Scenarios `st58-lpar-memory-layout` and `st58-vios-page-table-ratios` prove only
asserted configured values plus cleanup. OS400, controller current values,
activation capacity and positive Linux/KVM runtime remain unevidenced by this arm.

### Linux management roles (C05, arm 53)

The opt-in `lpar-linux-roles` arm creates one owned, inactive AIX/Linux fixture
with explicit dedicated never-share CPUs (minimum/desired/maximum one processor)
and memory (1024/2048/4096 MiB). When KVM prerequisites are admitted, creation
selects management false and KVM true with POWER10 in the same native record.
Both variants select the management field, including false, and require native
`lscomgmt -m <selected system> -F is_controller` value `1`. Controller mode passes
explicit apply false and omits the profile; classic profile support does not
authorize management-role selection. The full variant independently reads roles,
compatibility and resources, disables KVM, then changes management false→true→false
while KVM remains false. It does not activate a guest, install software, manage
keys, change the controller or rewrite an existing partition's resources.

Unknown management authority stops before fixture creation. If KVM evidence
is unavailable or ineligible but management-only admission succeeds, the same
arm omits KVM and POWER10 selection, verifies management false, and performs only
the two management updates. Independent reads must still expose both role values;
the known KVM value, compatibility and resources are preserved. Cleanup and
baseline comparison remain mandatory. This subset records explicitly labelled
management-only PASS/FAIL rows and emits no catalog observation or maturity
promotion. Generated matrices require context stating that KVM was not run.
The full KVM branch and its three catalog observations remain separate.

The committed captured system reports KVM capability false and FW950; it cannot
establish an eligible positive KVM run. Mocked eligible variants are synthetic.
A retained native management-false creation attempt on a null-controller target
was refused before any fixture was confirmed; recovery was clean and independent
baselines matched. This is refusal evidence, not a positive lifecycle claim.

A later, separately authorized finite execution packet must bind the exact
candidate HEAD and imported source provenance, target, explicit resources,
native controller authority and profileless effects, transport deadlines, cleanup/recovery
reserves and baseline facts before dispatch. Follow the shared preflight and
source-provenance procedure; private raw captures stay outside repositories.
The wrapper's maximum effects are one creation, three role updates and guarded
inactive-only matching-token deletion. Containment, ownership, admission and
independent verification add physical reads; these effect counts are not a
transport-request cap. Run only the named group:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-linux-roles
uv run --no-sync python scripts/live_lpar_linux_roles.py
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-linux-roles.json
```

Always run recovery, including after success, cancellation, transport failure or
unknown completion. The arm attempts owned inactive cleanup in `finally` and
compares independent before/after partition names and free processor/memory
inventory. Active, foreign-owned or unreadable fixtures remain untouched and
require operator inspection. An unconfirmed cleanup or baseline mismatch cannot
produce passing evidence. Generate any public, redacted, HEAD-bound evidence
through `scripts/live_test_evidence.py`; never publish raw result JSON or treat
configuration readback as Linux, KVM or management-controller deployment proof.


### Partition creation affinity groups (C08, arm 57)

LPAR and VIOS creation accept optional `affinity_group_id`: strict integer 1–255,
`none` for an explicit native no-group selection, or omission to preserve the native default.
CLI text is parsed into that scalar; booleans, floats, zero and 256 are rejected.
Selected-system native controller authority selects profileless creation or classic
named-profile grammar. Affinity does not imply Linux roles or their prerequisites.

The named `lpar-affinity-group` arm is excluded from default and `all` selections.
It creates `none` then `1` serially, using at most one owned inactive AIX/Linux
fixture with 2048 MiB desired memory and 0.5 desired processor units. Profile
application is disabled. A second fixture requires the first observation, guarded
deletion, absence witness and free-resource baseline comparison to pass.

Use a separately authorized exclusive window and deploy the exact candidate commit.
Verify deployed HEAD and imported package source, available resources, no stranded
scratch partitions, and the selected system before these separate invocations:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-affinity-group
uv run --no-sync python scripts/live_lpar_affinity_group.py
uv run --no-sync python scripts/live_test_recovery.py --results test-results-lpar-affinity-group.json
```

Preflight and configuration do not authorize writes. The wrapper accepts no extra
arguments; keep its default result files private. Run independent read-only recovery
after every attempt, including interruption, failure or apparent success. Unknown
identity, ownership or inactive state retains residue for operator inspection;
there is no automatic activation, profile mutation or retry.
Shared cleanup deletes only a freshly identified, matching-token inactive fixture.

Independent fresh contained identity, positive numeric partition ID and exact default-profile
identity precede raw selected `lssyscfg` reads. Classic saved `native-profile` must match
the request; `native-partition` has its own normalized value and comparison status.
Native value mismatch or unavailability cannot replace or erase independent saved proof;
contradictory identity still stops the workflow. Controller native equality supplies no
saved-proof source and remains incomplete. Failed/partial observations remain diagnostic.
The `saved-affinity-configuration` assertion requires both `none` and `1` saved proofs
and clean guarded cleanup. Current/pending semantics, runtime and physical placement
remain unproved. Earlier failed/source-only evidence is unchanged.

Scenario `st57-lpar-affinity-group-creation` supplies evidence only after an actual
candidate-bound run and clean recovery. Generate filtered evidence with
`scripts/live_test_evidence.py` and scan it before publication; never publish raw
results. Source closure establishes grammar and field availability only. Positive
creation transitions, controller behavior, VIOS and other hardware contexts remain
unevidenced until observed in separately authorized runs; acceptance stays in scope.

## Processor sharing and uncapped weight (ST59, named opt-in)

The `processor-sharing-weight` group and `scripts/live_lpar_sharing_weight.py`
run ST59 only. Neither the default selection nor `all` dispatches it. It creates
and deletes two sequential owned inactive AIX/Linux fixtures named
`hmcpctl-live-lpar-<8 hex>`. Each requests 1024/2048/4096 MiB minimum/desired/maximum
memory. The shared fixture requests 0.1/0.5/1.0 processing units and 1/1/2 vCPUs;
the dedicated fixture requests one CPU for each processor bound. At most one
allocation is retained at a time, conditional on confirmed cleanup. These small
requests describe the code, and do not guarantee HMC admission or available resources.

The shared sequence requests uncapped weight 64, explicit weight 0, capped mode,
and explicit uncapped weight 255, then requires capped+0 and weight256 refusals
with unchanged independent state. The dedicated sequence requests `keep_idle_procs`,
`share_idle_procs`, `share_idle_procs_active`, and `share_idle_procs_always`, then
requires weight256 and weight0 refusals with unchanged independent state. This
is 12 resource calls (eight positive and four refusal cases), two creates and at
most two guarded deletions, plus bounded reads. No mutation is automatically retried.

Creation requires this run's ownership stamp and suppresses profile apply.
Every submission requires a fresh token and independently contained UUID, name,
AIX/Linux type, inactive state and compatible configured/current sharing context.
Initial unavailable context means SKIP after safe cleanup; no setup apply or
activation initializes it. The arm independently reads configured/current mode
and each applicable weight after every case. Runtime availability is recorded
separately; no RMC, guest execution, profile persistence, default/reset weight or
state/release matrix is established. A later context mismatch stops that fixture.

Partial results are checkpointed before creation and every submission and after
known independent observations. A checkpoint failure stops forward effects and
the next fixture; only fresh-token, inactive-only cleanup of an attempted create
remains. Cleanup refusal or baseline drift cannot promote either scenario to
passed. The second fixture starts only after confirmed cleanup and restoration
of original partition names and free CPU/memory. The scenario IDs are
`st59-lpar-shared-weight` and `st59-lpar-dedicated-sharing`; skipped, incomplete
or unrun variants supply no verified evidence.

After separate operator hardware allocation and authorization, confirm that the
deployed candidate matches the commit being evaluated. Use existing credentials
and `system_name` configuration, and an absolute results path in an external
private directory. Run read-only recovery even after apparent success or failure:

```sh
umask 077
RUN_DIR=$(mktemp -d "${TMPDIR:-/tmp}/hmcpctl-st59.XXXXXXXX")
chmod 700 "$RUN_DIR"
uv run --no-sync python scripts/live_test_preflight.py --group processor-sharing-weight
uv run --no-sync python scripts/live_lpar_sharing_weight.py --results-file "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$RUN_DIR/results.json"
```

Recovery selects the shared scratch-prefix sweep from the existing ST59 run
header and system name, including pre-UUID/partial phases. Missing or unreadable
scope, partial execution and unreadable state cannot attest CLEAN. Recovery only
reads; inspect any reported residue before manual remediation. Keep raw results
and captures private; later public evidence must use `live_test_evidence.py`
with matching-commit and redaction checks. The proposed 20-minute budget is
unmeasured and is not an enforced timeout. ST59 has offline proof only until a
separately authorized matching-commit hardware run establishes live evidence.

## Inactive processor quantities (arm 56)

The opt-in `lpar-processor-quantities` group runs scenario
`st56-lpar-processor-quantities`. It creates one token-owned inactive AIX/Linux
fixture with 0.1/0.5/1.0 shared processing units, 1/2/4 virtual processors and
1024/2048/4096 MiB memory. Creation suppresses profile application. Independent
REST/native reads must agree on the complete current CPU and memory bounds. If
all current bounds are zero, the arm rechecks contained identity, ownership and
inactive state before applying the default profile once; mixed or malformed
bounds stop. Setup must establish positive current bounds before quantity calls.

The sequence removes 0.10 processing units, verifies zero-add as a no-op and
refuses an over-maximum add of 1.10. Separate readback compares all CPU and
memory bounds after each step; the first failed assertion stops the sequence.
Native refusal fails the arm and does not authorize activation, force, replay
or a substitute target. Positive add/set remain unrun by this wrapper; it does
not change pools or sharing mode. Cleanup deletes the matching-token inactive
fixture at 0.40 processing units and checks absence and
the independent names/free-resource baseline. Concurrent administrators cannot
be atomically fenced by these reads; use an exclusive approved window.

Deploy the exact candidate commit and verify that the executing build matches
it. Obtain a separate live window authorization and retain a clean independent
baseline. Set `RUN_DIR` to an already-created mode-0700 private directory outside
every repository and use `umask 077`. From the deployed repository, run:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-processor-quantities
uv run --no-sync python scripts/live_lpar_processor_quantities.py --results-file "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_recovery.py --results "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_evidence.py "$RUN_DIR/results.json"
```

The window controller retains stdout/stderr privately and bounds its requests,
deadlines and cleanup. Always run recovery after the wrapper, including failure
or apparent success, and compare the independent before/after baseline. Generate
public matrices only through the evidence script, scan their complete contents
for private identifiers and retain the exact tested commit. Never publish raw
results or invent a passing matrix.

At candidate `4dc91a1e`, the original four-case arm failed: removal to 0.40,
zero-add and over-maximum refusal passed, but the final inactive set to 0.50
returned `HSCL295A` / `HSCL7016 The partition must be running to perform this operation.`
The product reported rejected with unchanged before/after quantities of 0.40.
Six result rows passed and two failed; owned cleanup passed and independent
before/after baselines matched. This is not a passing complete native matrix.
The revised three-case arm has not yet run on hardware; it does not reclassify
that failed attempt or claim positive add/set evidence.

The bounded sequence does not prove dedicated CPUs, shared virtual-processor
changes, active/RMC operation, forced/no-RMC restart behavior, IBM i, or coupled
inactive CPU-and-memory reset. Those product contexts retain their typed contracts
and offline tests and need separate candidate-bound authorization and evidence.

### Positive processor add/set validation — unrun

Use a separately authorized candidate-bound window on an eligible owned running
shared AIX/Linux or VIOS partition with active RMC and dynamic-processor capability.
Independently record the current CPU/memory bounds, current and runtime quantities,
and system capacity; require at least 0.20 units of partition/system headroom and
valid entitlement/vCPU ratios. Through the existing `lpars processors` command or
`hmc_dlpar_proc` change input, set entitlement to current plus 0.10, add 0.10,
then remove 0.20. Check the complete resulting current and runtime CPU targets and
preserved current memory after each step before advancing. This separate procedure
is unrun, not another implemented wrapper or authorization to run one.

Retain ownership, containment, state, per-call/window bounds and independent baseline
checks. Partial, rejected or unverified outcomes stop for independent reconciliation
and approved recovery; no automatic inverse, activation, force, target substitution
or replay is implied. Forced/no-RMC, dedicated and other contexts need their own
explicit procedures and evidence; successful current readback alone is not guest proof.

## Standalone ST63 serial creation

ST63 is an opt-in native creation procedure, outside default runner and ST100
dispatch. It exercises the existing C11 native writer, shared serial admission
and fresh identity confirmation, plus a separate guarded LPAR ownership stamp.
It does not exercise the complete `create_and_stamp_lpar`/`create_vios` owners
or their CLI/MCP workflows. Its literal independent CSV oracle observes a saved
default-profile reciprocal pair; it proves no active traffic, boot or console
behavior. No hardware run or maturity promotion follows from its presence.

Root must separately approve the exact candidate and packet in a current exclusive
writer window. The budget is one fresh inactive fixture, exactly 1 GiB and one
dedicated CPU, one native create, one LPAR stamp where applicable, and at most one
conditional fresh-UUID delete. There is no existing-peer mutation, activation,
retry, fallback or recovery write. An uncertain call or observation stops effects.

Use operator-owned mode 0600 packet/preflight/result files in an existing private
mode 0700 directory outside the checkout. Never replace previous intent. The JSON
packet has exactly `candidate`, `expires_utc`, `system_uuid`, `partition_type`,
`name`, `caller_token`, `cleanup_authorized`. Candidate has exactly `commit`,
`tree` (40 lowercase hexadecimal each) and `hmc_identity`, whose exact fields are
`host`, `port` (strict integer 1–65535), `user`, `verify_ssl` (boolean),
`agent_id`; host/account/owner are nonempty strings. Owner is the effective
configured agent ID or `hmcpctl`. Effective connection, clean deployed HEAD/tree
and imported package source must match before authentication. Expiry is UTC ISO
8601. Partition type is `AIX/Linux`, `OS400` or `Virtual IO Server`; names match
`hmcpctl-live-serial-<8 lowercase hex>` and callers `q1772-<8 lowercase hex>`.
Cleanup authorization is a strict boolean: false allows preflight only.

After separately reviewing and approving that exact packet/window, run each
command separately through the deployed candidate:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-serial-adapter --packet "$PACKET" --packet-sha256 "$SHA" --output "$PREFLIGHT"
uv run --no-sync python scripts/live_lpar_serial_adapter.py --packet "$PACKET" --packet-sha256 "$SHA" --preflight "$PREFLIGHT" --results-file "$RESULTS" --grant-packet-sha256 "$SHA" --exclusive-writer-window
uv run --no-sync python scripts/live_test_recovery.py --serial-procedure --results "$RESULTS"
```

Check each exit separately. Failed preflight stops execution; failed execution
still requires read-only recovery. The grant digest and exclusive-window flag
are separate current-invocation operator assertions, not cryptographic grants.
Neither a packet nor retained preflight/journal authorizes effects after a crash.
Preflight must be younger than 60 seconds, and both partition feeds, complete saved
profiles and available CPU/memory must remain unchanged before creation. Residue
and unavailable classic observations refuse admission. The finite request selects
maximum 8 and same-partition reciprocal slots 2/3; every effect rechecks candidate,
connection, expiry and fresh invocation after recording durable pending intent.

Cleanup requires independently confirmed fresh contained inactive identity, exact
resources, literal pair evidence and current LPAR owner/caller where applicable.
Only that UUID may be deleted once; afterwards the complete baseline must match.
Recovery rereads the retained packet binding and baseline without adopting,
stamping, creating, deleting or resuming. Partial journals remain incomplete even
when their fixture is absent now. Retain uncertain residue for root/operator
reconciliation. Source rollback is a source/document revert, never an HMC action.

### VIOS pending-boot source diagnostic

The opt-in `vios-boot-source` procedure qualifies, rejects or holds one fixed
`csv-minimal-two-attribute-v1` encoder on one fresh inactive VIOS/release. It is
source evidence only: no product maturity, published native grammar, activation
or bootability claim follows. It is absent from ordinary/default/all dispatch.
See [ADR 0306](adr/0306-vios-boot-source-diagnostic.md) and the
[closed diagnostic contract](workflow/specs/2026-10-27-vios-boot-source-design.md).

Root first coordinates the exclusive writer interval and separately authorizes
this source execution and conditional exact-UUID cleanup. Packet fields, flags,
old receipts and a recovered marker cannot supply that operational authority.
Root must review the exact packet and raw-byte digest, deployed clean Git
commit/tree, selected twenty source hashes, effective profile endpoint/agent,
and bound Python 3.11.15 runtime. This is a deployment gate; the project's
Python floor and Linux amd64 CI verification targets are unchanged.
Use a fresh canonical external 0700 window; packet files and evidence are 0600.
Retain at least 168 MiB for bounded artifacts. The absolute window is 3200–7200
seconds; root supplies an outer deadline watchdog. A watchdog kill leaves unknown
execution, never proof of cancellation or authority to replay.

The fixture is exactly one `c09v-<24 nonce hex digits>` VIOS with its initial
ownership/caller marker atomic in creation. Its fixed envelope is min/desired/max
memory 1024/2048/4096 MiB, shared CPU 0.1/0.5/1.0, vCPU 1/1/2, uncapped,
dedicated memory and AME disabled, with `default_profile`. It is never activated.
The eight ordered literals are `c09-plain`, `c09,comma`, `c09=equals`, `c09'single`,
`c09"double`, `c09\slash`, `c09 space`, and `c09,='"\ combined`. The candidate
uses minimal CSV quoting for exactly two attribute cells and whole-record shell
quoting. No caller-selected literal, alternate encoding, retry or empty clear exists.

Execute each named phase once, only after root's current operational grant:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group vios-boot-source --packet "$INITIAL" --packet-sha256 "$INITIAL_SHA" --output "$WINDOW/preflight-initial"
```

Root binds the observed original B0 digest into a final packet, retaining the
same binding/window. Code never adopts or refreshes the packet's baseline.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group vios-boot-source --packet "$PACKET" --packet-sha256 "$SHA" --output "$WINDOW/preflight-final"
uv run --no-sync python scripts/live_vios_boot_source.py --packet "$PACKET" --packet-sha256 "$SHA" --output "$WINDOW/capture" --grant-packet-sha256 "$SHA" --exclusive-writer-window --fresh-vios-delete-approved
```

Durable intents and finite physical tokens precede one creation, at most eight
ordered boot attempts and one conditional owned UUID deletion. Each stage has
one logon/logout and closes only its own client/children. Capture ceilings are
830 REST, 40 SSH, 42 MiB accepted payload and 2600 seconds; each preflight and
recovery is 70 REST, 1 SSH, 4 MiB and 200 seconds. Aggregate ceilings are
1040 REST, 43 SSH, 54 MiB and 3200 seconds. These are conservative ceilings,
not allowances for additional probes: a maximum 9-VIOS/33-profile snapshot is
68 REST/1 SSH; admitted 8-VIOS/32-profile preflight is 64 REST/1 SSH.

B1 and independent full native N1 are fixed after verified creation. Every boot
observation must match full B1, including saved-profile ETags and available
capacity, and every native nonpending cell/header order must match N1, including
uptime. A pending text match with other drift is held. Final deletion needs
fresh contained identity, marker, inactivity and source/grant/reserve checks at
the physical DELETE boundary; full restored B0 and absence prove cleanup.
Malformed output, unknown completion, text mismatch, nonboot drift or failed
checkpoint holds every further resource effect, including deletion. No clear,
restore or guessed cleanup follows; root dispositions retained residue separately.

Read-only recovery is mandatory even after apparent success or failure, once
the capture process has terminated. It cannot repair unknown history with present
absence, and verifies capture and recovery session closure independently.

```sh
uv run --no-sync python scripts/live_test_recovery.py --vios-boot-source-packet "$PACKET" --packet-sha256 "$SHA" --results "$WINDOW/capture/results.json" --output "$WINDOW/recover"
uv run --no-sync python scripts/live_test_evidence.py "$WINDOW/capture/results.json"
```

Retain the first actual qualified/rejected/held findings and session evidence
privately. Publish only the filtered SOURCE ONLY rendering. Exit 0 for capture
requires all eight exact observations, confirmed deletion and closed own session;
recovery additionally requires complete historical proof, present B0/absence and
closed old/new sessions. Every other result is exit 2. Neither exit nor this
procedure promotes parent product readiness.



## Partition boot/start configuration (C09, opt-in ST68)

ST68 is a standalone, one-case procedure. It is excluded from default/all runner
selection. Source qualification of the eight fixed VIOS strings is separate;
no product live result follows from that source receipt or the offline tests.
Use a clean deployed candidate and a fresh separately authorized exclusive window.
The registered owners perform configuration only: no activation, profile apply,
second create, retry, seed/clear, pool change, ownership takeover or alternate encoder.

Prepare a private regular UTF-8 JSON packet (0600, <=1MiB) in a fresh operator-owned
0700 directory outside the checkout. Preflight/recovery evidence is bounded at4MiB, run
evidence at8MiB; packet/ST63 defaults remain1MiB. Oversized checkpoints preserve old
durable intent and stop without dropping data or claiming success. Exact packet keys are:

| Key | Required binding |
| --- | --- |
| candidate | Exact commit/tree (40 lowercase hex each) and hmc_identity with only host, port, user, verify_ssl, agent_id; no credential values |
| expires_utc | Aware UTC expiry, at most1200s ahead; never reset it between phases |
| system_uuid | Selected-system UUID, in any letter case as for every UUID in this packet |
| partition_type | AIX/Linux, OS400 or Virtual IO Server; source restrictions apply |
| name | Fresh absent hmcpctl-live-boot- followed by8 lowercase hex |
| caller_token | q1770- followed by8 lowercase hex, bound to this invocation |
| cleanup_authorized | true before any effect; only the case's guarded delete OR exact restoration |
| case | Exactly one of the finite cases below |
| controllers | [] except power cases:1–2 exact objects with kind, uuid, name, partition_id; unique contained identities and existing authorization |
| boot_target | null for creation; otherwise exact kind, uuid, name, partition_id, description of the already owned inactive target |

The14 exact cases are create-omitted, create-auto-0, create-auto-1,
create-monitor-0, create-monitor-1, create-mode-norm, create-mode-dd,
create-mode-ds, create-mode-of, create-mode-sms, create-power-ids,
create-power-names, boot-raw and boot-devices. OS400 mode cases refuse before effects.
Both controller selector bindings remain covered; native IDs are resolved by the product owner.

Creation requests one inactive fixture: min/desired/max1024MiB and one dedicated
min/desired/maxCPU, keep_idle_procs, max_virtual_slots8, no I/O/serial adapters.
The full current configuration remains observational, including inactive placeholders;
prove the fixed tuple through its unique contained saved default profile. Preserve all
foreign/current/profile XML, unknown I/O, profile ETags and system capacity exactly.
Creation permits at most one conditional owned deletion after fresh full guards.
VIOS creation alone also permits MAX1 existing ownership stamp after acknowledged
fresh creation and independent UUID/name/native-ID/inactivity/resource/foreign proof.
Intent precedes the stamp; any returned string acknowledges execution. Exact returned
and independently observed full expected owner/date/caller marker are separately required.
None/error/unknown or unverified marker stops all further effects, including deletion.
LPAR cases use their existing creator stamp; boot cases never stamp.

Boot cases select an already owned inactive AIX/Linux LPAR or VIOS. Before a test write,
the independently read exact nonempty baseline must pass the restoring raw validator:
printable Unicode, at least one non-whitespace character, <=16384 UTF-8 bytes, applicable
source. Prove both future serialized test/restoration payloads fit before the first write.
No empty baseline seed or clear is allowed. Raw case text is exactly
`  /dev/test,a=b"c'\d  `; devices are [/dev/test-a,/dev/test-b]. Restore at most once,
only after acknowledged independent test readback, fresh current==known last test value,
and exact protected current/profile/controller/foreign equality. Unknown or drift retains
named residue; no speculative restoration. The same public owner verifies restoration.

| Phase | REST | HMC SSH | Combined bounded transport bytes | Maximum |
| --- | ---: | ---: | ---: | ---: |
| preflight |32|4|4MiB|300s|
| run |64|8|8MiB|300s|
| read-only recovery |32|4|4MiB|300s|

Aggregate ceilings are128REST/16SSH/16MiB in the original1200s window. Count logon,
failures and logoff. Before constructing any client, use existing max_response_bytes
min(operator,262144), preserving a stricter operator value and binding unchanged port
explicitly; no fallback endpoint or authenticated config mutation. Native output and
individual request/command admission are bounded at65536bytes. Reads use at most2s,
ordinary writes/logoff20s and creation60s; remaining absolute deadlines may shorten them.
Reserve complete case/readback/cleanup/post-baseline/own-closeout requests and bytes
before effects, plus separate300s recovery and20s reap first; repeat suffix admission
before stamp/delete/restore. Unproved or unfittable routes HOLD with zero effects.

Original inventory is <=4partitions/8profiles and <=2controllers; creation adds at most
one partition/profile. Existing pool observations stay <=4; no new pool probe is added.
Offline physical-boundary proofs use an existing stricter operator response cap65536;
this is no availability claim. Under that cap, nonpower creation and both boot cases
fit their proved small inventories. Default clamp262144 may fail whole-route byte
reservation even when counts fit. Under the65536 cap, a power-selector case fits exactly
64REST when it creates an AIX/Linux LPAR and its one controller is the only original
partition and has no saved profile; it then runs. These need more than64REST and HOLD
before CREATE: a VIOS create, a controller with a saved profile (67LPAR/72VIOS), a second
original partition, or two controllers. Maximum inventory can likewise be read but
refuse the complete effect route. Never shrink a baseline, enlarge limits, adapt the
cap silently or retry to make a case qualify. These bounds do not narrow product APIs.

After actual deployment and separate authorization, set PACKET/SHA/PREFLIGHT/RESULTS to
fresh private paths and the exact raw packet SHA256. Use only these registered commands:

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-boot-start --packet "$PACKET" --packet-sha256 "$SHA" --output "$PREFLIGHT"
uv run --no-sync python scripts/live_lpar_boot_start.py --packet "$PACKET" --packet-sha256 "$SHA" --preflight "$PREFLIGHT" --results-file "$RESULTS" --grant-packet-sha256 "$SHA" --exclusive-writer-window
# After ANY attempted run is terminal/reaped, including nonzero/unknown, run recovery once:
uv run --no-sync python scripts/live_test_recovery.py --boot-start-procedure --results "$RESULTS"
uv run --no-sync python scripts/live_test_evidence.py "${RESULTS}.recovery.json"
```

Preflight must be0–<60s old and match exact candidate/import/runtime/trust/connection,
selected response cap and fresh full baseline. Current digest grant/exclusive invocation
is required before each effect; retained packet/preflight/journal never recreates authority.
Recovery uses a fresh independent read-only session and original results binding; expiry
never bars bounded read-only inspection. It retains the original run bytes and writes the
fresh .recovery.json sibling. CLEAN requires known complete history, closed own sessions,
fixture absence plus full original B0 (creation), or exact restored text plus full B0 (boot).
Missing evidence, unknown effects or drift stays HELD/UNKNOWN. A run header alone never
qualifies. The renderer emits only fixed case/status and tested revision, withholding all
provider fields. Inspect its output before any public use. This procedure grants no hardware.

## Entitled-memory statistics observation (D04, opt-in ST67)

The `lpar-memory-statistics` group runs scenario `st67-lpar-memory-statistics-reset`
only when explicitly selected; it is excluded from default/all runs. It requires a
separately provisioned, owned Running shared-memory LPAR or VIOS selected through
`LIVE_TEST_LPAR_NAME` (`lp3_name`), positive system AMS and complete identity/allocation
observations. A configured name does not prove fixture existence or eligibility.
This arm creates, converts, activates and deletes nothing. MCP requires an all-targets
connection grant; ST67 uses `ownership_override=False` and empty native reset settings.

Verify the deployed clean commit matches the candidate. Obtain a separate hardware
window with bounded controller/transport deadlines and owned-session closeout. Use an
existing private mode-0700 `RUN_DIR` outside repositories and `umask 077`; the wrapper
requires a fresh canonical output path. Persist baseline and intent before one reset.
The finite record contains baseline, reset intent, reset observation and final observation,
followed by the evidence row. Partial, malformed or missing records cannot confirm recovery.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group lpar-memory-statistics
uv run --no-sync python scripts/live_lpar_memory_statistics.py --results-file "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_recovery.py --memory-statistics --results "$RUN_DIR/results.json"
uv run --no-sync python scripts/live_test_evidence.py "$RUN_DIR/results.json"
```

ST67 recovery requires `--memory-statistics`. It admits a regular UTF-8 file of at most
1 MiB and rejects duplicate JSON members before credential bootstrap or HMC reads.
The generic recovery route refuses ST67; other arms keep their existing loader behavior.

Run independent read-only recovery after every attempt, including failure or apparent
success. It checks the same candidate, destination, fixture identity and preserved
allocation environment; it never resets, repairs or restores history. Recovery reports
OBSERVED/unavailable, with exit0 only for the complete successful record and preserved
environment, otherwise exit2/unconfirmed. It makes no CLEAN counter-history claim.
Native completion and independently usable before/after rows do not verify reset causality,
all counters or units. Different/equal/zero counters cannot establish or defeat reset proof;
`reset_verification` remains unavailable. Never retry after uncertainty. Raw results stay
private; publish only generated filtered evidence for the exact tested commit. No live
reset is evidenced by offline tests or the earlier dedicated-partition statistics read.


## Inactive creation memory (C07, opt-in arm 65)

The `creation-memory` group and `scripts/live_creation_memory.py` run one fixed
inactive case per invocation and are excluded from default and `all`. Follow the
[ST65 procedure](workflow/lpar-creation-memory-live-procedure.md) for the five
cases, local `.env` keys, exact commands and separate current root window/grants.
Maximum effects are one create, one LPAR stamp (zero VIOS stamps), and one
conditional exact fresh UUID delete, with profile application disabled and no
activation. Independent contained native profile XML, provider identity and
baseline checks gate verified classic evidence and cleanup. Uncertain or incomplete
creation, including controller designation gaps, preserves residue and stops.
Always run read-only recovery, including after apparent success. A journal or
saved grant cannot resume effects. Registration/offline proof supplies no native
configuration, activation, compression, paging capacity or failover evidence.

## Paging-VIOS switchover (D03, opt-in ST66)

The named `lpar-paging-switchover` group runs only ST66/scenario
`st66-lpar-paging-switchover`; it is excluded from `all` and unfiltered runs.
It uses an existing positively owned running shared-memory consumer and both
contained dedicated paging providers. Configure `LIVE_TEST_LPAR_NAME`,
`LIVE_TEST_PAGING_EXPECTED_CURRENT_VIOS` and `LIVE_TEST_PAGING_WRITER_WINDOW=true`.
The complete [procedure](workflow/lpar-paging-switchover-live-procedure.md) defines
clean deployed commit/tree binding, fresh private output, one forward checkpoint,
mandatory read-only `--paging-switchover` recovery after child termination, and
separately authorized restoration with its own fresh expected-current/window and
journal. Expected forward current-provider drift remains held; recovery never
mutates or rebases the original baseline. No live evidence is implied by this
procedure or its offline tests.

## Running client Ethernet update (N2, standalone ST69)

ST69 uses `scripts/live_ethernet_update.py` only; default, `all`, ST9 and ST100
never dispatch it. A fresh operator grant must identify one owned running LPAR's
expendable existing client adapter and explicitly authorize retaining the requested
change. This procedure creates, activates, stamps, deletes and restores nothing.
No hardware run is authorized by registering the procedure.

Create a mode-0600 packet in an operator-owned mode-0700 directory outside the
checkout. All paths must be canonical absolute paths; output files must be fresh.
The packet has exactly these fields:

```json
{
  "schema_version": 1,
  "candidate": {"commit": "<40-hex deployed HEAD>", "tree": "<40-hex HEAD tree>"},
  "hmc_uuid": "<console UUID>",
  "system_uuid": "<managed-system UUID>",
  "lpar_uuid": "<running owned LPAR UUID>",
  "adapter_uuid": "<contained expendable client adapter UUID>",
  "case": "qos-set",
  "expires_utc": "<future ISO-8601 UTC timestamp>",
  "retained_change_authorized": true
}
```

Choose exactly one fixed case: `tagging-enable`/`tagging-disable`, `vlan-replace`
(tagged, 101/102), `vlan-add` (tagged, 101), `vlan-remove` (101), `vlan-empty`,
`qos-set` (3), `qos-disable`, `vsi-set` (manager/type/version 1/2/3), or
`vsi-remove`. A case incompatible with its baseline refuses; do not substitute values.
Baseline and prewrite admission allow at most eight client adapters. Later bounded
observations retain inventory growth or disappearance as drift. A postwrite/recovery
slot is null only when a complete feed positively lacks the target; the original
binding retains its exact integer slot. Native SSH and REST are
both required. The clean deployed source/import path must match the packet commit/tree.
Select the existing connection profile consistently for all three commands with
`export HMC_PROFILE=your-profile` when needed; otherwise the default profile is used.
The generic preflight/recovery entry points do not accept `--profile`.

After computing the SHA-256 of the exact private packet bytes, use:

```sh
uv run --no-sync python scripts/live_test_preflight.py \
  --group client-ethernet-update --packet /private/st69/packet.json \
  --packet-sha256 "$packet_sha256" --output /private/st69/preflight.json
uv run --no-sync python scripts/live_ethernet_update.py \
  --packet /private/st69/packet.json --packet-sha256 "$packet_sha256" \
  --preflight /private/st69/preflight.json --out /private/st69/run.json \
  --grant-packet-sha256 "$packet_sha256" --exclusive-writer-window
uv run --no-sync python scripts/live_test_recovery.py \
  --ethernet-update-procedure --results /private/st69/run.json \
  --output /private/st69/recovery.json
```

The matching grant and writer acknowledgement must be current operator assertions;
retained journals never grant another effect. Always run independent read-only recovery,
including after refusal, interruption or apparent success. Inspect retained intent before
any new action. Generic recovery refuses ST69. Recovery reports
`retained_verified_change`, `observed_drift`, `unconfirmed` or `no_write_verified`;
it never proves restoration or permits an automatic retry.

Phase ceilings are preflight 24 REST/3 SSH/4 MiB/300 s, run 24/3/8 MiB/600 s,
and recovery 24/2/4 MiB/300 s: aggregate 72/8/16 MiB/1,200 s. Each phase uses one
own login/logout. The byte measure reserves configured retained-response/output caps
plus request/command sizes, including failed reads; it does not bound wire traffic,
delivered stream chunks or transient allocation. REST responses are capped at 256 KiB,
native output and commands/bodies at 64 KiB; packets at 1 MiB, journals at 4 MiB.
Owned worker supervision bounds the original phase deadline; killed workers cannot
establish remote logout. Missing closeout keeps evidence incomplete.

Publish only `scripts/live_test_evidence.py /private/st69/recovery.json` output.
Raw packets and journals contain private identifiers. Generated evidence names the
exact tested commit and fixed case; it makes no runtime traffic, VSI-registration,
saved-profile equality or universal eligibility claim. VSI removal remains unavailable
without a qualified positive oracle. Registration and offline tests add no live evidence.

## Single-backing vNIC creation policy (standalone #1827)

Version 1 of `scripts/live_vnic_creation_policy.py` exercises optional creation policy on an
**already owned, eligible LPAR**. It is separate from default/all runner groups.
It permits one vNIC create and, only after a complete successful result plus fresh
identity and baseline checks, one removal of that captured slot. It never creates
or activates an LPAR, changes another backing, or updates an existing vNIC.
The current SR-IOV mutation admission remains HMC V10R3 M1060 / model 8375-42A.
This procedure is implemented but optional-policy hardware qualification is unrun.

Use an exclusive writer window and a clean checkout at the exact candidate commit.
Run `just setup` there; the procedure verifies that the imported package comes from
that checkout. Keep credentials in the configured profile. Prepare a private,
mode-0600 UTF-8 JSON packet in an existing private directory. Unknown or duplicate
keys, nonfinite numbers and invalid types are refused. Its exact fields are:

| Field | Value |
|---|---|
| `version` | Integer `1` |
| `configured_profile` | Existing connection profile name |
| `hmc_identity` | Object with exact `host` string and integer `port` |
| `expected_commit` | Full lowercase 40-hex candidate commit |
| `system_uuid`, `lpar_uuid` | Existing contained system and LPAR UUID strings |
| `expected_lpar_id` | Positive integer native partition ID |
| `owner_token` | Exact unique caller token from the fixture's ownership stamp |
| `selector` | Object containing string `vios_name`, `vios_lpar_id`, `adapter_id`, `physical_port_id`, and decimal-string `capacity_percent` |
| `port_vlan_id` | Integer `0..4094` |
| `policy` | Object with any selected subset of the five creation arguments below |
| `baseline_sha256` | Initially `null`; subsequently the preflight's 64-hex digest |
| `expires_at` | Positive integer Unix expiry time for the exclusive writer window |
| `exclusive_writer_window` | `true` |
| `allow_one_create` | `true` |
| `allow_captured_slot_cleanup` | `true` |

The configured agent must own the fixture and its REST/SSH descriptions must agree
with `owner_token`. Policy values use the normal add contract: integer
`pvid_priority` (`0..7`); `allowed_vlan_ids` (unique integer list `1..4094`, or
`"all"`/`"none"`); `allowed_os_mac_addrs` (unique 12-hex MAC list, or `"all"`/`"none"`);
boolean `auto_priority_failover`; and 12-hex `mac_addr`. Empty lists are refused;
use `"none"`. Omitted/null fields remain unselected. A packet with no selected
policies exercises the legacy path and earns no optional-policy verification credit.
The complete encoded optional-policy attribute record is limited to 65,536 UTF-8
bytes; this is application policy, not a claimed HMC list-count limit.

Run read-only preflight with the initial packet and a fresh output directory:

```sh
uv run --no-sync python scripts/live_test_preflight.py \
  --group vnic-creation-policy --packet "$PACKET" \
  --packet-sha256 "$PACKET_SHA256" --output "$PREFLIGHT_OUTPUT"
```

`PACKET_SHA256` is the SHA-256 of the exact packet bytes. Preflight writes its
`baseline_sha256` into private `results.json`; it never rewrites the packet.
After `READY`, copy that digest into the packet, recompute its hash, and repeat
preflight with a new output directory. `SKIP` is an ineligible environment and
provides no live proof. A refused or uncertain preflight does not authorize capture.

For the approved, still-unexpired window, invoke the actual named arm once:

```sh
uv run --no-sync python scripts/live_vnic_creation_policy.py \
  --packet "$PACKET" --packet-sha256 "$PACKET_SHA256" --output "$CAPTURE_OUTPUT"
```

Always run independent read-only recovery, including after `CLEAN` or an error:

```sh
uv run --no-sync python scripts/live_test_recovery.py \
  --vnic-creation-policy-packet "$PACKET" --packet-sha256 "$PACKET_SHA256" \
  --results "$CAPTURE_OUTPUT/results.json" --output "$RECOVERY_OUTPUT"
```

Each output path must be new, with a private existing parent and no symlink
components. Journals are atomically saved before each allowed mutation and limited
to 5 MiB. Packet input and every REST response/SSH output are limited to 1 MiB.
Preflight/recovery each allow 120 seconds and at most 24 REST plus 24 SSH calls;
capture allows 300 seconds and at most 48 plus 48. Counts include this process's
own logon/logoff and reserve one REST slot for logoff. The exercised offline happy
path uses 8 REST/15 SSH for preflight, 20/45 for capture and 5/4 for recovery;
these are synthetic transport measurements, not hardware results.

Any unknown completion, changed identity, slot/backing replacement, policy mismatch,
foreign inventory drift, journal failure or exhausted bound prevents further
mutation. `MANUAL_RECOVERY` is not a retry instruction: retain the original packet
and journal for operator investigation. Read-only recovery may run after expiry;
it cannot declare `CLEAN` from absence alone when the original journal is incomplete
or uncertain. `CLEAN` confirms the observed baseline and captured history, not
traffic, failover behavior, cross-process locking or product maturity. Raw results
contain private identities and must never be pasted into public issues or PRs.

## Source-only vNIC update qualification (version 2, #1828)

The same registered preflight, standalone capture and independent recovery commands
above accept a separately admitted version-2 source packet. This is an implemented
offline-tested diagnostic, not qualified native update support. Hardware execution,
final budget/window admission and product maturity remain separate operator decisions.
It remains outside default/all groups; it never prepares or activates an LPAR.

Version 2 has exactly the same sixteen top-level keys as version 1, plus the four
keys below. Set `version` to integer `2`; all other identity, destination, commit,
expiry, private-file, baseline and writer acknowledgements retain their constraints.
There is no supplied slot or command: the one created vNIC determines the target.

| Additional key | Required value |
|---|---|
| `purpose` | `"update-mode-source"` |
| `case` | Exactly one fixed case from the list below |
| `expected_lpar_state` | Exact nonempty printable partition state; both contained REST views must agree |
| `allow_one_update` | `true` |

The `policy` object has exactly `pvid_priority`, `auto_priority_failover`,
`allowed_vlan_ids` and `allowed_os_mac_addrs`: scalars must be explicit (including
zero/false). For the six fixed cases each list must contain exactly one valid
finite member; the `finite-update` case below has its own list rule. No
`mac_addr` input is allowed; generated MAC is independently observed and preserved.
`port_vlan_id` remains an explicit integer `0..4094`. The six fixed cases are
`vlan-replace-all`, `vlan-replace-none`, `vlan-remove-last`, `mac-replace-all`,
`mac-replace-none` and `mac-remove-last`. Use one packet and one separately admitted
window per case, never an automatic six-case batch or alternative-encoding retry.

After the usual preflight/digest binding, capture records B0, creates one fresh
single-backing vNIC, independently verifies its singleton B1 baseline, and attempts
one native update. B2 independently observes the selected raw policy and bounded
preservation of the captured identity, MAC, backing/capacity and foreign inventory.
For the six fixed cases, only acknowledged completion, literal expected
`all`/`none` and unchanged preservation qualify the case. Clear means explicit `=none`, never reset or omitted
policy; an empty, missing or malformed readback is unavailable, not positive `none`.
Remove-last is a distinct hypothesis with the same literal `none` candidate oracle.

Submission is `not_dispatched`, `completed`, `rejected` or `unknown`. Rejection
requires a completed native nonzero refusal code; `refused` qualification also needs
independent unchanged readback. Other uncertain outcomes remain unresolved and
stop later effects. Selected-policy evidence survives a later preservation read
failure, but cannot authorize cleanup by itself. No retry, rollback or reseed occurs.

Only a qualified B2 permits removal. Existing fresh removal checks must still match
the exact qualified object and owned fixture; observed drift disarms the remove.
B3 must restore B0. Always run the separate read-only recovery command against the
original packet and capture journal, even after CLEAN. It recomputes source history,
ordered exact commands/intents, removal observations, original session closure and
current baseline. Absence alone cannot clear incomplete or uncertain history.
The residual race after the final observation is not an atomic HMC guarantee.

Version-2 caps are 24 REST/24 SSH/120 seconds for preflight and recovery, and
48 REST/56 SSH/300 seconds for capture. These implemented bounds still require
operator admission before hardware. Offline physical-boundary traces measured
8/15 for preflight, 23/50 for ordinary capture and 5/4 for recovery. Capture with
ManagedSystem null-property fallback measured 31/50; native ownership-name fallback
measured 23/53, and both expansions together measured 31/53. An empty containment
feed stopped preflight at 6/0 with own logout.
These are synthetic observations, not hardware ceilings or measurements of every
combination. Version-1 limits remain unchanged.

One REST slot and the final 15 seconds are reserved for own logout. Before each
physical create/update/remove, require respective remaining REST/SSH budgets of
24/26, 17/18 and 7/6, plus 15 body seconds after durable intent persistence. Tests
exercise count exhaustion, independent wall expiry, journal latency and refreshed
dispatch time. The inherited 1 MiB I/O and 5 MiB atomic journal limits apply; a
failed/oversized intent save prevents dispatch and preserves the preceding journal.

Future submission exceptions retain `source.submission_error`: type, a private
64KiB UTF-8 message prefix, explicit truncation and existing native metadata.
The field is null before/no submission error. Invalid text is replaced safely;
unprintable exception text gets an explicit marker. This diagnostic cannot promote
unknown submission or authorize cleanup. Keep it private with the complete journal;
never paste it into an issue, PR or matrix. It cannot recover a previously lost error.

Output is labelled `vnic-update-source SOURCE ONLY`. Its private version-2 history
carries `evidence_class=source-only`, never optional-policy verification credit.
CLEAN establishes only the bounded stored-policy/history observations. The public
updater remains #1858 work; `all` minus finite members still has no justified
positive oracle.

#### Finite update case (#1857)

A version-2 packet with `case` `"finite-update"` adds one key, `update`. The six
fixed cases reject that key. The
[finite update design](workflow/specs/2026-11-04-vnic-finite-update-cases-design.md)
defines the rules; the operator-facing summary is:

- `policy` is the creation baseline. Scalars are explicit. Each list is a finite
  nonempty list, `"all"` or `"none"`.
- `update` is a nonempty list of `{"field", "operation", "value"}` actions, at
  most one per field. `set` applies to `port_vlan_id` (0..4094), `pvid_priority`
  (0..7) and `auto_priority_failover` (bool). `set`, `add` and `remove` apply to
  `allowed_vlan_ids` and `allowed_os_mac_addrs`, with finite nonempty values.
- The packet is refused before any effect when:
  - a `set` repeats the baseline;
  - a value is a sentinel;
  - a list action meets a sentinel baseline;
  - an `add` repeats a member;
  - a `remove` names a member not present, or every member;
  - two list values contain a comma.

The harness derives one `chhwres -o s` record. Pairs follow the field order above,
and any quoted list moves to the end. Policy verification compares each action
field's canonical readback with its expected value: the set value, the union for
`add`, or the remainder for `remove`. Preservation restores B1's cells in those
fields and then requires B2 to equal B1. Budgets, removal, recovery and output
labels are the version-2 ones.

The planned case set is eleven packets, one window each, in the design's order. It
exceeds the fixture's six source histories, so the fixture is removed with the
ownership-checked inactive-only `hmcpctl lpars delete` afterwards. Remove a
non-qualified case's captured slot with the ownership-checked
`hmcpctl network remove-vnic` before the next case. The next preflight must
reproduce the fixture baseline.

#### Recorded source outcomes (#1856)

All six fixed cases ran once each on HMC V10R3 M1060 at commit
`300cf9de1245e5d0c845c09c9584863194346b78`. They used one owned inactive fixture,
`port_vlan_id=0`, and singleton finite baselines for both lists. No case qualified.
In every case the independent readback showed the selected policy unchanged and
preservation unchanged:

| Case | Native reply | Harness submission | Recorded outcome |
|---|---|---|---|
| `vlan-replace-none` | exit 1, "An invalid attribute value was entered" naming `allowed_vlan_ids=none`, no HSCL code | `unknown` | refused, text-evidenced |
| `vlan-remove-last` | `HSCLAB1F` Allowed VLAN IDs for a virtual NIC cannot be removed | `rejected` | refused, HSCL-coded |
| `mac-remove-last` | `HSCLAB20` Allowed O/S defined MAC addresses for a virtual NIC cannot be removed | `rejected` | refused, HSCL-coded |
| `vlan-replace-all` | exit 1, invalid attribute value naming `allowed_vlan_ids=all`, no code | `unknown` | refused, text-evidenced |
| `mac-replace-all` | exit 1, invalid attribute value naming `allowed_os_mac_addrs=all`, no code | `unknown` | refused, text-evidenced |
| `mac-replace-none` | exit 1, invalid attribute value naming `allowed_os_mac_addrs=none`, no code | `unknown` | refused, text-evidenced |

The harness classifies a rejection only by an HSCL refusal code. It therefore
keeps the four sentinel cases as `unknown`/`unresolved`, and their capture and
recovery histories remain MANUAL_RECOVERY. Calling those four cases refused rests
on the HMC's message text plus the unchanged independent readback. That reading
is the operator's recorded decision, not a harness classification. A reviewer may
disagree.

On this HMC, `all` and `none` are therefore creation-only values for these lists.
An existing vNIC cannot have its last allowed VLAN or MAC member removed.

Each refused case's captured vNIC was removed separately, under its own grant,
through the ownership-checked `hmcpctl network remove-vnic`. The next case's
fresh preflight reproduced the original fixture baseline each time. The failed
source histories disarm the fixture's own cleanup by design. The fixture was
therefore deleted through the ownership-checked inactive-only
`hmcpctl lpars delete`. A later fixture preflight and recovery reproduced the
pre-fixture baseline. None of this is product update support.

A version-2 source case's own recovery record is the only part of it that can be
published (ADR 0371). Render it with
`uv run --no-sync python scripts/live_test_evidence.py <recovery.json>`, which
prints the case, the commit, the packet digest and fixed status words. The
renderer refuses capture, preflight and fixture records, incomplete records, and
records whose session did not close. A refused case's recovery is never CLEAN, so
its row reads HELD, and its refusal code and HMC text stay in the private capture
journal. Raw journals and snapshots stay private.


#### Recorded finite update outcomes (#1857)

The finite cases ran once each on HMC V10R3 M1060 against one owned inactive
fixture. The fixture was prepared, and W1 through W2b ran, at commit
`ec993f1e65c2984c5cfda5bb860d054b17e86d32`. W3 through W11 and the fixture
deletion ran at `acde3f572bebddad8babb6189e3e231bc07f2af4`. That commit is the same
harness with main's REST keep-alive fix (#1926) merged in, and the update record
built at its command site with identical bytes.

Every baseline used `port_vlan_id=0`, `pvid_priority=0` and finite lists unless the
table says otherwise. W1 created its vNIC with `auto_priority_failover=0`. W2 is
listed with its baseline. Every later case used `auto_priority_failover=1`. VLAN
IDs and MAC addresses are shown as tokens.

| Case | Baseline | Record | Submission | Policy | Preservation | Outcome |
|---|---|---|---|---|---|---|
| W1 | failover 0 | `pvid_priority=5` | completed | verified | drifted: `auto_priority_failover` 0→1 | unresolved |
| W2 | failover 0 | `auto_priority_failover=1` | completed | verified | unchanged | qualified |
| W1b | failover 1 | `pvid_priority=5` | completed | verified | unchanged | qualified |
| W2b | pvid 5, failover 1 | `auto_priority_failover=0` | completed | verified | unchanged; pvid stayed 5 | qualified |
| W3 | VLAN `none` | `port_vlan_id=<V1>` | completed | verified | unchanged | qualified |
| W4 | VLAN {V1} | `"allowed_vlan_ids=<V2>,<V3>"` | rejected `HSCLAB1F` | unchanged | unchanged | refused |
| W5 | VLAN {V1} | `allowed_vlan_ids+=<V2>` | completed | verified | unchanged | qualified |
| W6 | VLAN {V1,V2} | `allowed_vlan_ids-=<V2>` | rejected `HSCLAB1F` | unchanged | unchanged | refused |
| W7 | MAC {M1} | `"allowed_os_mac_addrs=<M2>,<M3>"` | rejected `HSCLAB20` | unchanged | unchanged | refused |
| W8 | MAC {M1} | `allowed_os_mac_addrs+=<M2>` | completed | verified | unchanged | qualified |
| W9 | MAC {M1,M2} | `allowed_os_mac_addrs-=<M2>` | rejected `HSCLAB20` | unchanged | unchanged | refused |
| W10 | VLAN {V1}, MAC {M1,M2} | `allowed_os_mac_addrs-=<M2>,"allowed_vlan_ids+=<V2>,<V3>"` | rejected `HSCLAB20` | unchanged, VLAN add not applied | unchanged | refused |
| W11 | VLAN {V1} | `port_vlan_id=<V2>` | rejected `HSCLAB12` | unchanged | unchanged | refused |

Each qualified case removed its own vNIC, and its independent recovery reached
CLEAN. W1b's first recovery came back MANUAL_RECOVERY only because its own logoff
was disconnected. One read-only re-run reached CLEAN. W3's first capture attempt
stopped on a REST disconnect before any effect. That disconnect led to #1926.

On this HMC, then:

- **An omitted `auto_priority_failover` resets to its default (1)** when a
  `chhwres -o s` update changes another field. An omitted `pvid_priority` is not
  reset.
- **`pvid_priority` and `auto_priority_failover` updates qualify.** A
  `port_vlan_id` change from 0 qualifies with allowed VLAN IDs `none`.
- **`HSCLAB12` refuses a port VLAN ID change between zero and nonzero while
  allowed VLAN IDs are configured.** Its text reads "The port VLAN ID cannot be
  changed from zero to a non-zero value or from a non-zero value to zero when
  allowed VLAN IDs are configured."
- **Allowed VLAN and MAC lists are add-only on an existing vNIC.**
  - `+=` qualifies.
  - `-=` is refused for any member, not only the last.
  - A `=` replacement that drops an existing member is refused with the same
    codes.
  - A replacement that only adds members was not tested.
- **A record carrying several pairs is applied or refused as a whole.** In W10 a
  refused MAC removal also left the VLAN addition unapplied. No two-list record
  qualified, because W10 combined a refused removal.

Each refused or unresolved case's vNIC was removed separately, after a read-only
inventory check, through the ownership-checked `hmcpctl network remove-vnic`. The
fixture was then deleted through the ownership-checked inactive-only
`hmcpctl lpars delete`. A witness fixture preflight returned READY and its recovery
UNCHANGED, which reproduces the pre-fixture baseline.

One REST session may have persisted until the HMC's own timeout: W1b's first
recovery logoff. Each case's recovery record renders through
`scripts/live_test_evidence.py` under the rule in
[the #1856 outcomes](#recorded-source-outcomes-1856). A `finite-update` row does
not name its operands. Only the packet digest ties it to a W label, and only for
someone who holds the private packet. Raw journals stay private. None of this is
product update support; that remains #1858.

### Public vNIC policy updater qualification (#1858)

`hmcpctl network update-vnic-policy` (ADR 0332) offers one change per request and
always submits the current `auto_priority_failover`. That pairing, and multi-member
list additions, were not in the #1857 case set, so these cases run once through the
CLI on an owned fixture before the updater is called qualified. Each step needs a
root grant naming the exact commit; a stop below ends the window.

1. Prepare one owned inactive fixture with the version-3 `prepare` packet, exactly
   as in [the retained fixture prerequisite](workflow/specs/2026-11-01-vnic-retained-fixture-design.md),
   requiring READY/UNCHANGED, then PREPARED/RETAINED.
2. Create vNIC 1 with `hmcpctl network add-vnic --yes --port-vlan-id 0
   --pvid-priority 0 --no-auto-priority-failover --allowed-vlan-ids <A>
   --allowed-os-mac-addrs <M1>` and its single backing, and read it with
   `hmcpctl network list-vnics --json`.
3. Run each case with `hmcpctl network update-vnic-policy --yes <system> <fixture>
   <slot>` and the one option shown, keeping the printed JSON as the case's private
   journal. Every case must report `submission` `completed`, `readback.status`
   `verified`, `preservation` `unchanged` and the record shown:

   | Case | Baseline | Option | Record |
   |---|---|---|---|
   | U1 | vNIC 1 | `--pvid-priority 5` | `pvid_priority=5,auto_priority_failover=0` |
   | U2 | U1's result | `--add-allowed-vlan-ids <B>,<C>` | `auto_priority_failover=0,"allowed_vlan_ids+=<B>,<C>"` |
   | U3 | U2's result | `--add-allowed-vlan-ids <D>` | `auto_priority_failover=0,allowed_vlan_ids+=<D>` |
   | U4 | U3's result | `--add-allowed-os-mac-addrs <M2>,<M3>` | `auto_priority_failover=0,"allowed_os_mac_addrs+=<M2>,<M3>"` |
   | U5 | U4's result | `--add-allowed-os-mac-addrs <M4>` | `auto_priority_failover=0,allowed_os_mac_addrs+=<M4>` |
   | U6 | U5's result | `--auto-priority-failover` | `auto_priority_failover=1` |
   | U7 | vNIC 2 | `--port-vlan-id <V>` | `port_vlan_id=<V>,auto_priority_failover=0` |

   vNIC 2 is created like vNIC 1 but with `--allowed-vlan-ids none`, after vNIC 1 is
   removed with `hmcpctl network remove-vnic --yes`.
4. Remove vNIC 2 the same way, delete the fixture with the ownership-checked
   inactive-only `hmcpctl lpars delete`, and run a witness fixture preflight and
   recovery, which must return READY and UNCHANGED. The witness is a fresh
   `prepare` packet whose `baseline_sha256` binds the pre-fixture baseline digest
   from step 1, so its preflight refuses anything but that exact baseline. Its
   preflight first waits for the allocation counters to settle (see
   [witness settling](#witness-settling-after-a-fixture-delete)); record how many
   settling reads and snapshots it took. The witness packet is read-only
   evidence: give it the shortest expiry the window allows and never pass it to
   the capture wrapper, because its bound digest would satisfy a creation.

Stop on any other case result, on any vNIC or partition the fixture does not own
appearing in a read, and on any preflight drift. On a stop, keep the result, take a
read-only `list-vnics`, and leave removal and fixture deletion to a separate grant,
as #1856 and #1857 did. VLAN IDs, MAC addresses and the fixture's names are private
operator values; the public record uses the tokens above.

#### Recorded updater outcomes (#1858)

The cases ran once each through the CLI on HMC V10R3 M1060, at commit
`188b9fc34dfec9a5f9c83afb1f52aca99ac00353`, against one owned inactive fixture.
Every case returned `submission` `completed`, `readback.status` `verified`,
`preservation` `unchanged`, `changed` true and the exact record in the table above.
U1–U5 kept `auto_priority_failover` at 0 through the explicit pair, and U4/U5 left
U2/U3's VLAN additions in place.

| Case | Outcome |
|---|---|
| U1–U6 (vNIC 1) | qualified |
| U7 (vNIC 2) | qualified |

Both vNICs were created and removed through `add-vnic` and `remove-vnic` with
verified results, and the fixture was deleted through `hmcpctl lpars delete`. The
first witness preflight returned READY but with a different baseline, and its
recovery returned MANUAL_RECOVERY: the system's available CPU and memory and its
hypervisor memory still carried the deleted fixture's 0.05 units and 512+32 MiB, and
were moving during recovery. A fresh read-only witness a few minutes later returned
READY and UNCHANGED at the pre-window baseline. A witness taken immediately after
deleting a fixture can therefore see its allocation not yet released. The raw
results stay private. Configuration readback is not traffic or failover evidence.


The `vnic-creation-policy` named owner also accepts a separate version-3
`vnic-source-fixture` packet. Its explicit action is `prepare` or `cleanup`.
This is a prerequisite only: it creates no vNIC, runs no source case, proves no
native update support and grants no hardware window. Use the packet schema and
fixed refusal policy in [the fixture design](workflow/specs/2026-11-01-vnic-retained-fixture-design.md).
Root must admit the exact candidate, target, input histories and each window.

Use fresh private0700 directories and0600 packet/history files. A prepare packet
names one fresh `hmcpctl-vnic-fixture-<16hex>` and matching
`q1828-fixture-<16hex>` caller, the configured profile, exact candidate commit,
HMC host/port, system UUID, expiry and explicit writer/effect acknowledgements.
It has null baseline/preparation journal, `none-invoked` and an empty source list.
Never adopt or re-stamp an existing inactive partition.

Run the ordinary named preflight with the original packet bytes and their SHA256:

    uv run --no-sync python scripts/live_test_preflight.py --group vnic-creation-policy --packet /private/prepare.json --packet-sha256 <SHA256> --output /private/prepare-preflight

Then independently recover that exact preflight packet/result before progressing:

    uv run --no-sync python scripts/live_test_recovery.py --vnic-creation-policy-packet /private/prepare.json --packet-sha256 <SHA256> --results /private/prepare-preflight/results.json --output /private/prepare-preflight-recovery

Require READY followed by UNCHANGED. Bind the returned canonical baseline SHA256
in a new packet file, retaining the old bytes, and compute the new raw packet hash.
Only then use the existing capture wrapper with the bound packet:

    uv run --no-sync python scripts/live_vnic_creation_policy.py --packet /private/prepare-bound.json --packet-sha256 <SHA256> --output /private/prepare

Independently run the same recovery entrypoint using the bound packet and
`/private/prepare/results.json`, with a new output directory. Require PREPARED
followed by RETAINED before any separately admitted source-v2 preflight. Preserve
captured UUID/id, saved default profile/ETag, caller and empty-vNIC baseline.
The fixed tuple is512/512/1024MiB, shared capped0.05/0.05/0.05 units,
vCPU1/1/1 and8virtual slots. Missing capacity/alignment/minimum eligibility
refuses; never increase resources or switch modes to force the test through.
All six allocation counters must be available and strictly scalar before create.
This fixed fixture requires assigned memory+512MiB and current and pending
available CPU-0.05 exactly. Hypervisor memory may rise by 0..64MiB in whole
logical memory blocks (observed +48MiB and +32MiB), and current and pending
available memory must fall by exactly 512MiB plus that rise. Stamping must not
move any counter. These are acceptance values, not general allocation costs. Other raw
fields and scalar attributes remain exact. Only a proven fresh pre-stamp target
may omit REST Description, paired with independently blank native text; owned
and stamped descriptions remain mandatory. A cleanup counter lag is a failure,
even if independent recovery later sees the exact original baseline.

Cleanup is another explicit packet and window. Bind the original successful
preparation journal and either an explicit `none-invoked` declaration with no
source records, or `complete-set` with every invoked source packet, capture and
independent recovery path (at most six). Empty or omitted evidence is not a
no-source declaration. Known failed, uncertain or partial attempts disarm
cleanup even when current vNIC inventory is empty. Do not rerun or delete the
containing LPAR to conceal partial source residue.

Run cleanup's preflight/recovery, bind its fresh retained baseline into a new
cleanup packet, then run the same capture wrapper and independent recovery with
that packet. Require CLEAN from both cleanup and recovery. Identity, caller,
profile/ETag, inactive state, foreign preservation and empty-vNIC equality must
still hold at the physical DELETE boundary. No override or power operation exists
in this purpose. Any MANUAL_RECOVERY result stops the enclosing workflow; retain
private artifacts and let root determine a separately authorized recovery.

Fixture caps are per stage: preflight64REST/40SSH/240s (both actions; ADR 0370
amends the 120s in the fixture design to hold the settling wait), prepare96/24/300,
cleanup128/64/300 and recovery32/24/120. These include physical fallback paths
and own sessions; source-v2 retains its separate caps. Body effects require fresh
post-intent suffix/time reserves; one REST slot and15s are reserved for logout.
REST/native output is1MiB, own journal5MiB, source evidence at most66MiB across
six separately bounded records. No cap is an operational admission. Keep raw
packets/results and terminal captures private; publish only redacted evidence through the
normal evidence route. HMC execution and publication remain root-owned holds.

#### Witness settling after a fixture delete

A managed system can take time to release a deleted partition's allocation. On
HMC V10R3 M1060 in the #1858 window, the counters still carried a just-deleted
fixture's 0.05 units and 512+32 MiB when the witness preflight read them, were
still moving when its recovery read them, and were back at the pre-fixture values minutes later; the #1857 window
saw no lag. This is observed behaviour on one HMC, not documented HMC behaviour,
and the bound below is a judgment, not a measured release time (ADR 0370).

So every version-3 `prepare` preflight reads only the managed system's memory and
processor sections, at most 12 times and 10 seconds apart, before its full
snapshot. Each read is journaled in the preflight result's `settling` record.
When two consecutive reads are equal it takes the full snapshot and journals its
digest. The snapshot is the baseline only if its sections equal that settled read
and, when the packet binds `baseline_sha256`, its digest matches. Otherwise the
plateau was a held allocation, not a settled one, and reading continues; a new
snapshot waits for the counters to move and hold still again. Between reads only the six allocation counters above may
change, each only in its release direction (available memory and processor units
up, assigned and hypervisor memory down), and their total movement may not exceed
one fixture's allocation. Any other change, the wrong direction, or twelve reads
without an accepted snapshot fails the preflight as MANUAL_RECOVERY. Each refused
plateau costs a full snapshot, so the stage's REST or time cap can also end
settling earlier, as MANUAL_RECOVERY naming the exhausted cap. Settling
performs no write and retries no effect. Its recovery revalidates the `settling`
record and then compares one fresh read with the settled baseline, exactly once.
A READY result with a bound digest, two settling reads and one snapshot means no
lag was observed and settling was not exercised.

Settling governs only the `prepare` preflight. It does not change the cleanup
rule: cleanup still requires the restored baseline immediately after its own
delete, and a later settled witness never turns a failed cleanup CLEAN. A witness
whose counters never reproduce its bound pre-fixture digest within the bound
fails; run another read-only witness later, as #1858 did.

#### Recorded witness settling outcome (#1936)

The rule ran once on HMC V10R3 M1060 at commit
`2886a0069219ae6599d1af166f6f41de8ee7c57b`. A fresh fixture was prepared
(READY/UNCHANGED, then PREPARED/RETAINED; its preflight settled at read 2) and
deleted through the ownership-checked `hmcpctl lpars delete`. The bound witness
preflight started a few seconds later. Its first settling read still carried the
fixture's allocation. The second, 10 seconds later, had released 544 MiB of current
and pending available memory, 32 MiB of hypervisor memory and 0.05 current and
pending processor units; assigned memory did not move. The third read equalled the
second, and the one snapshot matched the bound pre-fixture digest: READY in 32
seconds and 12 REST requests, then recovery UNCHANGED. The settling path was
exercised. The raw results stay private; `scripts/live_test_evidence.py` has no
route for fixture journals.

## Shared processor pool update

The opt-in `shared-processor-pool-update` group (ST75) uses a non-default,
unconfigured placeholder slot with zero maximum and reservations. It verifies the
slot has no members, checkpoints the original fields, gives it a temporary name,
sets a one-unit maximum and a 0.05-unit reservation, then restores the original
values. The authorization must cover that managed system and processor pool.
Use a fresh absolute results path in a private directory outside the checkout.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group shared-processor-pool-update
uv run --no-sync python scripts/live_shared_processor_pool.py --results-file "$POOL_RESULTS"
uv run --no-sync python scripts/live_test_recovery.py --results "$POOL_RESULTS"
```

Run recovery after each attempted arm. It independently checks the original UUID,
name, maximum and both reservation fields. A changed or unreadable slot requires
inspection of the private baseline before another write.

## Partition processor pool assignment

The opt-in `partition-processor-pool` group (ST76) creates an owned inactive scratch
partition. A configured non-default pool must have enough unreserved headroom. The arm
checks the default pool's physical capacity before the outward move. Each leg reads the
partition and target membership and reports the saved profile separately. The arm then
deletes the inactive scratch partition and compares system resources with the baseline.

```sh
uv run --no-sync python scripts/live_test_preflight.py --group partition-processor-pool
uv run --no-sync python scripts/live_partition_processor_pool.py --results-file "$results"
uv run --no-sync python scripts/live_test_recovery.py --results "$results"
```

Use the private results-file and evidence procedure above. ST76 supplies inactive
configuration evidence. Running pool membership requires separate observation.

### Recorded inactive round trip

Recovery reported a clean system after the run. The following matrix was generated from
the tested commit. Running DLPAR behavior remains unevidenced.

Live run on `f6b1d1c07818b0df980767eddca7d81162a50551`

Group: `partition-processor-pool` · Schema version: `(not set)` · Subtasks dispatched: `[76]` · Finished: `2026-11-19T19:58:17.235004+00:00`

**TOTAL 6** · PASS 6 · FAIL 0 · SKIP 0

| Subtask | Tool | Status | Result | Timestamp |
|---|---|---|---|---|
| 76 | `pool fixture intent` | PASS | observed | 2026-11-19T19:56:58.683040+00:00 |
| 76 | `pool move independent readback` | PASS | observed | 2026-11-19T19:57:42.178409+00:00 |
| 76 | `pool move independent readback` | PASS | observed | 2026-11-19T19:58:02.871265+00:00 |
| 76 | `hmc_delete_lpar` | PASS | observed | 2026-11-19T19:58:12.302264+00:00 |
| 76 | `system baseline compare` | PASS | observed | 2026-11-19T19:58:17.017344+00:00 |
| 76 | `hmc_dlpar_proc` | PASS | passed | 2026-11-19T19:58:17.017588+00:00 |

Rendered by `scripts/live_test_evidence.py` from the run's own results document. Row `data` and `note` fields and the document's `hmc` block are withheld: they carry HMC-derived text that is redacted only on FAIL rows.
