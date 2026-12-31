# Live hardware access

The previous live-test runner, recovery scripts and release qualification commands
have been retired. Historical procedures in decision records and design documents
are for reference only. Only the standalone checks below provide
current procedures. This checkout provides no general mutation procedure or
[release qualification](development.md#evidence-gate).

Get explicit operator approval for the target and the exact checks before contacting
an HMC or VIOS. Confirm the deployed commit and keep credentials, raw output and
equipment identifiers private. CI and `just` recipes must never contact hardware.
If a previous run needs recovery, stop and coordinate with the operator using the
private records for that run. Never infer a clean system from missing results.

The read-only capture procedure below collects examples for offline tests. It
provides no release credit. Use a checkout prepared with `just setup`.

## Standalone fleet inventory

This read-only check covers `system.list` and `capacity.report` under #2630.
It has no release credit. Stop if a previous recovery is unresolved.

1. Use a stable, clean checkout prepared with `just setup`. Privately verify
   the deployed full commit and its installed facade. Check the existing
   named profile, exact DNS host or IPv4 address, explicit integer REST port,
   credentials, CA or pin, verified SSH route and known hosts. Confirm that
   any configured CA bundle is readable. The REST client loads it after the
   native inventory. Keep TLS and SSH verification enabled and use finite
   positive timeouts. Remove overrides
   in any case including `GIT_*`, `HMC_*`, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
   `SSLKEYLOGFILE`, `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY`.
2. Obtain and privately record explicit approval for this commit, endpoint,
   profile and entire fleet before connecting. Include session and discovery
   reads, managed system summaries, details and possible name searches,
   partition feeds and the native commands below. The flag acknowledges
   prior authorization. Do not use CI or a `just` recipe.
3. Require full visibility, a stable, nonempty operating fleet and unique
   system names starting with an ASCII letter, digit or underscore. Subsequent
   characters can also include dots, hyphens and internal spaces. Confirm
   the native field support and units for this firmware. Run once.

```sh
uv run --no-sync python scripts/check_fleet_inventory.py \
  --profile '<profile>' --hmc-host '<host>' --approve-fleet
```

Compare UUIDs, exact names and operating state against
`lssyscfg -r sys -F uuid,name,state`. Expect detail with metadata for each
member. Capacity must cover those systems and match `lshwres` at
`--level sys` for each unique name. Compare configurable and currently
available memory (MiB) and processor units. Partition counts are unverified.

Expect two short commit results with `cleanup=not-needed`. No resource is
changed. A lost logoff can leave a session until timeout. Exit 0 requires
two passes. Exit 2 means local refusal, 1 a failed check and 130 interruption.
A missing result, unavailable commit, failure, interruption or skipped
operation requires private investigation. Stop and retain the evidence
outside Git. Sequential reads cannot detect a change between samples that
leaves no observable difference.

## Standalone named-system inventory

Run this read-only #2651 check independently of fleet inventory. No release
credit or hardware authorization follows from its installation.

1. Stop on unresolved recovery. Prepare a clean checkout with `just setup`.
   Privately confirm the deployed full commit and imported facade. Review the
   existing named profile, exact DNS or IPv4 host, explicit integer REST port,
   credentials, CA or pin, effective SSH route and known hosts. Keep verification
   enabled for both transports and use positive finite timeouts. Remove
   overrides in any case including `GIT_*`, `HMC_*`, `SSL_CERT_FILE`,
   `SSL_CERT_DIR`, `SSLKEYLOGFILE`, `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY`.
2. Obtain and privately record approval for the commit, endpoint, profile,
   unique system name and UUID, session, discovery across the HMC and the
   reads below. Discovery includes native system inventory and REST system
   summaries. Allow selected system detail and possible name search, scoped
   guest and VIOS feeds, guest detail, optional profiles, quick states,
   ownership descriptions and virtual switches. The flag acknowledges
   prior approval. Do not run in CI or a `just` recipe.
3. Require full visibility on a stable operating system with guests, VIOS
   and switches. Use a system name starting with an ASCII letter, digit
   or underscore. Subsequent characters may include dots, hyphens and
   internal spaces. Confirm the native fields, CSV output and states for
   this firmware. Quote the approved values and run once.

```sh
uv run --no-sync python scripts/check_system_inventory.py \
  --profile '<profile>' --hmc-host '<host>' --system '<system-name>' \
  --system-uuid '<system-uuid>' --approve-discovery
```

Compare `lssyscfg -r sys` UUID, name and operating state with discovery and
detail. On that system compare `lssyscfg -r lpar` UUIDs, names, IDs, roles,
Running or Not Activated states and guest descriptions with the scoped
inventories, guest details, quick states and advisory ownership. Require
one printable line per native record. An empty description can be absent
in REST. Compare `lshwres -r virtualio --rsubtype vswitch` fields `vswitch`
and `switch_mode` by name, ignoring mode case. Numeric switch IDs and UUIDs
are checked for uniqueness on REST only. No profile comparison is made.

Expect seven short commit results with `cleanup=not-needed`. Only seven
passes give exit 0. Exit 2 means local refusal, 1 a session, comparison or
read failure and 130 interruption. The first result includes session setup.
A rejected logoff marks the last result as failed even if the switches match.
A lost logoff may leave a session until timeout. Stop on missing, skipped or
failed evidence. Investigate privately outside Git. No resource is changed.
Sequential observations cannot detect a change hidden between samples or a
shared omission.

## Standalone volume-group inventory pilot

This read-only pilot implements #2631 under #2630; it gives no release credit.
The operator and #2633 own live approval, execution and the later go/stop decision.
It changes no hardware and needs no recovery or cleanup operation. Do not run it
when a previous run has unresolved recovery. No pilot table or release checklist
is produced; #2643 owns the later manual release checklist and policy.

1. Prepare a clean separate checkout at the full approved commit with `just setup`.
   Confirm that deployed checkout and its imported facade match that commit. Privately
   record the commit, existing profile, HMC endpoint and ports, system and VIOS names,
   UUIDs and approved resource scope. Obtain explicit approval for those targets and the
   facade inventory, native identity and `viosvrcmd`/`lsvg` reads below. The flag only
   acknowledges that prior approval. No CI or `just` recipe performs these reads.
2. Privately review the existing profile's endpoint, credentials and trust settings.
   TLS and SSH host-key verification must be enabled, with the existing CA/pin and
   known-host/key/password setup intact. Remove `HMC_*`, `SSL_CERT_FILE`,
   `SSL_CERT_DIR`, `SSLKEYLOGFILE`, `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` overrides (including
   mixed/lower case), and `GIT_*` variables that can redirect commit attribution
   before invoking; never print their values. A profile password
   may use its existing unrelated `password_env` variable. REST logon retains the
   client's implicit-port fallback from 443 to 12443; approve both or explicitly
   set the existing profile `port` to the single approved port. Native reads use SSH.
   Existing SSH configuration remains enabled. Effective destination, route and
   options can differ by SSH client and from profile values. Before approval,
   review the authorized native client's settings and route for this account;
   another client's resolution is not proof. The script neither inspects nor
   refuses SSH configuration. Native identity checks happen after authentication
   and can discover a destination mismatch only after the initial native read.
3. After approval, run this one file with exact names and the approved profile host:

   ```sh
   uv run --no-sync python scripts/check_volume_groups.py \
     --profile <existing-profile> --system <system-name> --vios <vios-name> \
     --hmc-host <approved-profile-host> --approve-read
   ```

   Native `lssyscfg` verifies system/VIOS UUIDs, exact names, role and parent before
   `viosvrcmd -p` addresses the explicit VIOS name for `lsvg` and `lsvg NAME`.
   Facade inventory uses the verified VIOS and system UUIDs. No numeric conversion
   is needed. The complete nonempty scoped group-name
   set and total/free capacities must match the facade; HMC Atom UUIDs are distinct
   from native VG identifiers. Native PP counts × PP MiB and facade GiB × 1024 are
   compared exactly in MiB. Unknown units, missing/duplicate values and observed
   disagreements fail, as do command errors, labeled stderr, malformed required
   fields and facade free-space diagnostics. Unrelated detail stdout is not
   interpreted. Sequential reads are not atomic;
   changes between samples can escape detection. Unsupported vocabulary fails closed.
4. Retain required native/facade observation evidence, exact identities, authorization
   and safe result privately outside Git for independent review. The script emits
   only scenario, full tested commit, PASS/FAIL/INTERRUPTED and cleanup=not-needed;
   it writes no raw capture. Exit 0 means verified sampled agreement, 1 a check/read
   failure, 2 a local precondition failure and 130 interruption. For failure, inspect
   profile, checkout and native observations privately with the operator; no automatic
   retry or release qualification follows. #2633 owns any subsequent approved run.

## Standalone owned-LPAR description pilot

This independently runnable pilot implements #2632 under #2630. It exercises
`lpar.get_description` and `lpar.set_description`; it gives no release credit.
Operator/#2633 own live approval, execution, the separate offline interruption
demonstration and the later go/stop decision. Implementation and tests grant no
hardware access. Never invoke it from CI, a `just` recipe or an automatic retry.

1. Prepare a clean separate checkout at the full approved commit with `just setup`.
   Confirm its imported facade matches that commit. Privately record the existing
   named profile, HMC endpoint/ports, exact system and scratch LPAR names and UUIDs.
   The LPAR must be disposable, owned by this profile's effective agent and have
   native guest role `aixlinux` or `os400`. Obtain explicit approval for native
   identity/description and facade system/LPAR/description reads, one temporary
   text write and restoration of the complete original field without override.
2. Review the existing profile, TLS and SSH trust and the actual native client's
   effective route/settings for this account. SSH configuration stays enabled and
   may change the intended destination or options; clients can differ. The script
   neither inspects nor refuses configuration. Another client's resolution is not
   proof. Preserve existing credentials, CA/pin, known-host and key/password setup.
   Remove connection/trust/proxy and Git attribution overrides listed in the
   inventory procedure above, including mixed/lower case. An existing unrelated
   password_env remains usable. Approve the existing implicit REST logon fallback
   from port 443 to 12443 or configure the existing profile's single approved port.
3. Before invocation, secure one exclusive writer for the entire check and recovery
   window. Confirm no earlier pilot or other writer has an unresolved or in-flight
   write. Under the approved read scope, privately record the entire original
   description using both the facade and direct native observations below. Require
   exact agreement, printable ASCII and no comma, equals sign, double quote or
   control character: otherwise the current facade cannot restore it exactly.
   Require one leading `[hmcpctl owner:AGENT created:YYYY-MM-DD]` matching the
   effective agent, optionally followed immediately by one `[caller TOKEN]`.
   Caller tokens follow the existing 1–64 printable ASCII character grammar, with
   no whitespace, record delimiters, brackets or backslash.
   Require the entire original field to contain at most 128 ASCII characters so it
   can be restored. Preserve the complete original, including spaces and caller.
   Never use `.strip()`;
   remove only one final record LF from facade stdout. An earlier
   `hmcpctl description pilot ` marker prohibits another attempt.
4. Privately retain the full tested commit and pre-record the intended plain text:
   `hmcpctl description pilot ` followed by its first 12 hexadecimal digits. The
   complete temporary field is the unchanged original ownership/caller prefix, one
   space and that text. Require this entire field to contain at most 128 ASCII
   characters too; never truncate or normalize the owner, caller, original or spaces
   to fit. An 88-character prefix plus the 39-character separator/payload totals 127.
   The script refuses either oversized entire field before writing, with
   `FAIL cleanup=not-needed`. Results and private records retain the full commit.
   Original and temporary fields use the core shared description validator;
   its 128-character limit follows the HSCLC474 observation at
   `f333390c71894808c54da02a1cad25a39a13449a` during #2633, not qualification of
   other firmware. Core creation and provision also reject an oversized composed
   owner/caller stamp before submission, including provision dry runs.
   Record approval, identities, baseline and the recovery sequence below
   before any write. The same commit produces the same marker, so the marker alone
   cannot identify a run: exclusive access and absence of earlier uncertain writes
   are required. The flag acknowledges these prior operator checks; it grants no access.
5. After approval, invoke this one script with each argument exactly once:

   ```sh
   uv run --no-sync python scripts/check_lpar_description.py \
     --profile <existing-profile> --system <system-name> --system-uuid <approved-uuid> \
     --lpar <scratch-name> --lpar-uuid <approved-uuid> \
     --hmc-host <approved-profile-host> --approve-write
   ```

   Each sample checks facade exact names and both pinned UUIDs/parent, independently
   using `lssyscfg -r sys -F uuid,name` and `lssyscfg -r lpar -m SYSTEM -F
   uuid,name,lpar_env,description`. Native shell arguments are quoted. Description
   reads/writes use the approved UUIDs. Complete native/facade field agreement is
   required. A fresh unchanged baseline precedes the plain-text write; complete
   temporary verification and a fresh guard precede the full-original restoration.
   Conflicting or unreadable verification stops further automatic writes. An
   uncertain write reply permits one bounded guarded observation/restoration path;
   it remains a failing operation even if cleanup is verified. No write is retried.
6. Retain private observations and safe results outside Git for independent review.
   The script prints only two operation lines with full tested SHA or unavailable,
   PASS/FAIL/INTERRUPTED and cleanup=not-needed/restored/unresolved. It writes no
   raw capture or journal. Exit 0 requires the complete verified round trip;
   1 means check failure, 2 local precondition failure, 130 interruption. Interruption
   takes precedence over a simultaneous cleanup failure. `not-needed` means no write
   was dispatched by this invocation. `restored` proves a sampled entire-original
   match on the approved identity; it cannot turn a failed operation into a pass.

### Description interruption and recovery

Do not rerun the pilot to recover. Missing output, abrupt process death, a second
interruption or cleanup=unresolved requires a stop and operator coordination using
the private record. Preserve exclusive access and resolve any still-running native
write before another mutation. When completion cannot be established, leave the run
unresolved; a snapshot of the original after an uncertain temporary dispatch cannot
exclude a later write. Never infer recovery from an absent record or acknowledgement.

For the approved recovery, use that same clean commit/profile and the previously
recorded identities and values. Repeat the native system and partition CSV reads
above. In a Python async function/session, enter
`async with api.HMCClient(load_profile(PROFILE)) as hmc`. Use
`await api.get_system(hmc, SYSTEM)` and
`await api.get_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM_UUID)` to require exact names,
both original approved UUIDs, original parent and an owned guest. Compare native
description with `(await api.get_lpar_description(hmc, LPAR_UUID,
system_name_or_uuid=SYSTEM_UUID)).value`, removing only its final record LF. Preserve
the original agent/caller prefix. Stop on a changed identity, owner/caller, conflicting
or unreadable evidence; do not overwrite someone else's value.

If the entire field equals the pre-recorded temporary field, and the operator has
confirmed this run's write completed and authorizes restoration, call
`await api.set_lpar_ownership_description(hmc, LPAR_UUID, ORIGINAL,
system_name_or_uuid=SYSTEM_UUID, ownership_override=False)` once using the entire
pre-recorded original. Recheck the same identity, native field and facade field
against the entire original after success or a lost restore reply. A failed
readback or any other current field leaves cleanup unresolved and prohibits another
write. If it already equals the original and no write remains pending, record the
verified restoration without writing. Retain failures and recovery evidence privately;
manual cleanup never changes the pilot's failed result or supplies release evidence.

## Standalone disposable LPAR lifecycle

**Hold execution and the #2643 checklist until #2652 and #2663 both land.**
The complete cycle creates a guest, attaches an Ethernet adapter, saves a new
profile and deletes the guest. Each live run needs separate operator approval.
Expansion approval grants no hardware access or release credit.
Never run this command from CI, a `just` recipe or an automatic retry.

### Before approval

1. Prepare a separate clean checkout with `just setup`. Confirm the deployed
   checkout and imported facade match the full approved commit. Review the
   existing named profile, credentials, exact host, explicit REST port, finite
   positive HTTP and SSH timeouts, CA or pin and SSH host keys. Keep TLS and
   SSH verification enabled. Check the native client's effective SSH route and
   options for this account before approval. SSH configuration stays enabled
   and identity checks happen after login. Remove overrides in any letter case,
   including `GIT_*`, `HMC_*`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `SSLKEYLOGFILE`,
   `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY`.
2. Obtain explicit approval for this commit, profile, endpoint, exact system
   name and UUID, all reads below, a fresh unused name, dedicated CPU count,
   memory in MiB and one fresh caller token. Include creation of one inactive
   AIX/Linux guest and its default profile, the native ownership stamp,
   addition of one untagged client adapter, one SaveCurrentConfig job and
   irreversible deletion of the guest by original UUID including its children.
   Use positive decimal CPU and memory counts. Each sets minimum, desired
   and maximum to the same value. Verify availability separately. Configurable
   memory is a ceiling. Approve the free slot (1–65535), port VLAN (1–4094),
   exact switch name and numeric ID (0–65535) and a fresh profile name
   distinct from the default. This script conservatively limits that name to
   31 characters based on the profile copy refusal recorded in ADR 0242.
   This is a local admission rule. Use decimal numbers without leading zeros.
3. Reserve exclusive access through recovery. Require full visibility, a stable
   operating system and no outstanding operations or unresolved recovery.
   Under the approved read scope, privately record the authorizations, exact
   targets, baseline below, expected stamp, recovery steps and operator contact.
   Arrange to retain independent observations including the original creation
   receipt, adapter UUID and MAC, profile UUIDs and original job handle and
   outcome outside Git. The command keeps its baseline in memory and prints
   no guest identity. Stop if this record cannot be kept. Remain the sole
   writer for this entire interval, including both freshness checks.
4. Use a caller of 1–64 printable ASCII characters without spaces, comma, equals,
   double quote, brackets or backslash. Require the complete description to fit
   128 ASCII characters and the native attribute record. Expect exactly
   `[hmcpctl owner:AGENT created:YYYY-MM-DD] [caller TOKEN]` with the profile's
   agent ID (default `hmcpctl`). Avoid a local date change. If the date changes
   between preparation and stamping, the stamp can differ and deletion stops.
   A name or stamp alone never identifies a guest for recovery.

### One approved invocation

After the hold is lifted, substitute the exact approved, shell-quoted values.
The flag acknowledges prior approval for the whole cycle.

```sh
uv run --no-sync python scripts/check_lpar_lifecycle.py \
  --profile '<profile>' --hmc-host '<profile-host>' --system '<system-name>' \
  --system-uuid '<system-uuid>' --lpar '<unused-name>' --caller '<fresh-token>' \
  --cpus '<dedicated-count>' --memory-mib '<memory-MiB>' \
  --slot '<slot>' --vlan '<port-vlan>' --switch '<switch-name>' \
  --switch-id '<switch-id>' --fresh '<new-profile-name>' --approve-write
```

- Before the baseline, read the management console UUID and version. Require
  agreement on the two later version reads. The console entry UUID and its
  supplied AtomID must agree. The feed ID identifies the collection. Expect one
  direct VersionInfo with Version, Release and ServicePackName. The optional
  ManagedSystems group must be a direct child of the console. Its direct
  links must be related, use the approved HTTPS origin and point through
  this console to distinct ManagedSystem UUIDs. Check each reply independently.
  Continue to verify the approved system separately. Check each resource link in its
  original position. Match Atom SELF to the requested feed or identified
  member and console links to this console or its collection. Match explicit
  parent paths to the approved system and guest. Check referenced partitions
  against native membership and referenced system switches against the switch
  listing. For unrelated children without separate observations, check the
  supported association, parent, resource type and UUID syntax only.
- Resolve one virtual switch by both name and ID on the approved system.
  Its UUID must remain stable across the baseline, each subsequent inventory
  and the restoration check. Require two exact REST system lookups, agreeing summaries,
  operating details, parent identities and a positive `ConfigurableSystemMemory`
  in MiB. The direct admission read must agree before creation. Check native
  `lssyscfg` system and partition UUIDs, names, IDs and roles against the
  scoped REST inventories. Include VIOS separately. Require the name free in both.
  Each supplied partition type must match the native role for that UUID.
  Only unrelated partitions can omit their type.
- Include nonempty system-wide profile (`lssyscfg -r prof`) and Ethernet
  (`lshwres -r virtualio --rsubtype eth --level lpar`) controls. Each row must
  match a partition name and ID. Require unique profile names and adapter slots
  per partition, slots 1–65535, nonzero unicast MACs (12 hex digits), port VLAN
  IDs 1–4094 and nonempty switch names.
- Require one synchronous REST receipt with the new UUID, matching parent,
  guest identity and default profile. Confirm the new native inventory before
  the SSH description write. Require agreement with subsequent scoped listings,
  guest reads, ID-filtered native detail and profile feed and detail. Expect
  one default profile, inactive state, the exact stamp, no network devices and
  an empty client adapter feed. Unrelated controls must still match the baseline.
- Check identity, native ownership and caller before each dependent write.
  Add one adapter to the original UUID with an empty pre-write feed.
  Compare any returned adapter with the new scoped inventory, including
  UUID, slot, MAC, port VLAN, switch ID and disabled tagging. Check the guest
  link and native row, including switch name and a MAC unique to this guest.
  Repeat the snapshot before proceeding. No unrelated controls may change.
  At creation and on every subsequent guest read, require the client SCSI
  group to be absent or empty, with no client members. The approved slot
  must be below each supplied configured or current maximum on the guest
  and below the configured maximum when supplied on the fresh profile.
- Require a supported console version and two checks that the requested profile
  is absent. Submit once. Wait within the facade's poll deadline, then verify
  using the same job ID and original link when supplied. Each acknowledgement,
  poll and verification must agree with this save and contain no error, including
  in the surrounding feed. Stop on an HMC diagnostic or a conflicting Web
  profile identifier. The script checks the observations needed for this
  save and relies on existing readers for general XML handling.
  Require one job in a supported Web or UOM format. The save identifies
  the guest by UUID. Never continue after a job status regression.
  Accept Atom job links only directly on the feed
  or entry. Check each original SELF path and the route the client will
  request against the job ID. Only a rotating UUID can extend that path.
  A matching `nulljobs` companion can corroborate the job ID but cannot
  select a route. Accept request echoes only in the relative
  `LogicalPartition/<UUID>/do/SaveCurrentConfig` form.
  Require successful completion, zero return code,
  no diagnostic result and matching target, operation and profile echoes.
- Check both the profile feed and detail against the guest and the approved
  resources. Require consistent dedicated CPU and memory ranges, exactly
  the approved Ethernet adapter with its slot, switch ID, VLAN and MAC,
  and no client SCSI adapters. Compare both
  current configuration reads. Repeat the snapshot. Check that the default
  profile identity and selection are unchanged, the fresh profile is distinct
  and both native names match. Other default fields can go unmeasured.
- Require final ownership and caller confirmation and the facade power check
  before one scoped deletion by the original UUID without override. Require an
  empty synchronous acknowledgement, a complete bounded 404 at that UUID and
  the restored baseline including absence of leftover profiles and adapters.
  A rejected response carrying status 404 cannot prove absence.

The script checks original link spellings before resolving their targets.
Require ASCII relations and paths starting with `/rest/api/uom/` on the
approved origin, either with one leading slash or in an absolute HTTPS URL.
The default profile’s `AssociatedPartition` must use absolute HTTPS on that
origin. A root-relative parent can stop the run even with the right guest UUID.
Only the matching job companion and save request echo above may omit this
prefix. Encoded aliases, dot segments, queries and fragments stop the script,
even a trailing `?` or `#` with no value.

This script can stop on valid firmware responses that use unfamiliar associations,
registry relation URIs, shorthand paths or other unsupported forms. Guest
profile and adapter links must use the exact relation `related`. Even a matching
optional `type` declaration on those links stops this script. In checkouts
that predate the #2662 fix, the facade can also refuse absolute job links with
a mixed-case configured host.
Confirm compatibility during planning. Do not change the approved target or
retry a write after a refusal.

### Stop and recover

The command checks response framing throughout, including session and power reads.
It refuses any `Location` or `Content-Location` header, even one identifying the
correct target. Sparse or unsupported resource layouts, missing job evidence
or an unfamiliar console response can also stop a valid cycle. After a write,
reconcile privately even if a reply appears to identify the intended guest.

Expect four lines for `lpar.create`, `adapter.add_network`,
`lpar_profile.save_current` and `lpar.delete`. Each gives the scenario, full
commit when available, PASS/FAIL/INTERRUPTED/SKIP and cleanup. Exit 0 requires
four passes and `cleanup=restored`. Exit 2 means a
local refusal, 1 a failed check and 130 interruption. `cleanup=not-needed` means
no guest creation attempted. A lost logoff can leave a session until timeout.

On any failure, missing result, interruption or `cleanup=required`, stop and keep
exclusive access. Never rerun to recover. A lost creation reply allows at most one
native inventory check. A lost attachment or save reply allows one read-only
native sample of the inventory, guest, profiles and adapters. In either case
leave cleanup to the operator. A lost deletion reply allows one bounded absence
and restoration check. Even verified restoration then leaves deletion failed.
Interruption or a trust failure can prevent reconciliation entirely.

With the operator, verify the terminal outcome of every submitted operation using
the private evidence. For a save, identify the original job and confirm it has
ended. Check the fresh profile against the recorded guest and adapter. A profile
name alone cannot establish the job outcome. Do not resubmit or delete on doubt.
Recheck the approved system, original UUID, caller, ownership,
power state and child identities before any separately authorized recovery. Never
adopt an existing or replacement guest, override ownership or guess an unknown
UUID. Require direct bounded absence for any created UUID and repeat the full
baseline comparison after recovery. Sequential reads can miss concealed changes.
If any effect or identity remains uncertain, keep recovery open with the operator.

## Standalone processor and memory changes

This check covers `lpar.dlpar_proc` and `lpar.dlpar_mem` under #2636. Expansion
approval grants no hardware access or release credit. Never invoke this from CI,
a `just` recipe or an automatic retry.

### Prepare one owned guest

1. Use `just setup` in a separate clean checkout. Confirm its deployed commit
   and imported facade match the full approved SHA. Verify the existing named
   profile, host, explicit REST port, credentials, finite positive timeouts,
   CA or pin and SSH host keys. Check the native client's effective SSH route
   and options for this account. Keep TLS and SSH verification enabled.
   Remove overrides in any letter case including `HMC_*`, `GIT_*`, `SSL_CERT_FILE`,
   `SSL_CERT_DIR`, `SSLKEYLOGFILE`, `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY`.
2. Obtain explicit approval for that deployment, endpoint, profile, exact
   resources, reads below, temporary increments and restorations. Reserve
   exclusive access through recovery, full visibility and one disposable
   AIX/Linux guest owned by the profile's effective agent. Require no unresolved
   or pending work. Keep a private record outside Git of approval, identities,
   baseline, temporary targets, operator contact and recovery steps before writing.
3. Under approved read access, match the exact operating frame and running guest
   names and UUIDs, parent, numeric guest ID, full ownership description and
   current profile in HMC REST and native evidence. Require active RMC, both
   dynamic capabilities, dedicated resources, an idle guest and profile sync
   Disabled. Do not change sync mode. Record partition limits, free frame capacity
   and memory region size in MiB. Require room for one CPU and one region.
4. Use `lssyscfg -r sys -F uuid,name,state` and `lssyscfg -r lpar -m SYSTEM -F
   uuid,name,lpar_id,lpar_env,state,rmc_state,curr_profile,sync_curr_profile,description`.
   For that frame and `--filter lpar_ids=ID`, read `lshwres -r proc -m SYSTEM --level lpar`
   and `lshwres -r mem -m SYSTEM --level lpar`. Require current, pending and running counts
   to agree with each other and REST. Record `run_procs` and `run_mem`. Separately
   read `lssyscfg -r prof -m SYSTEM --filter lpar_ids=ID -F
   lpar_id,lpar_name,name,desired_procs,desired_mem`. Record the current profile's
   own saved pair even when different. Stop on any conflict with the approved
   record. Keep the checkout, profile and guest under exclusive control.

### Run once and verify

Substitute the approved shell-quoted values. The flag acknowledges prior approval.

```sh
uv run --no-sync python scripts/check_lpar_dlpar.py \
  --profile PROFILE --hmc-host HOST --system SYSTEM --system-uuid SYSTEM_UUID \
  --lpar GUEST --lpar-uuid GUEST_UUID --current-profile CURRENT --approve-write
```

The script calls `hmcpctl.api.set_lpar_processors` for one extra CPU and restores
the original count before `set_lpar_memory` adds one region and restores memory.
Each step needs fresh direct HMC and REST observations. Only the selected runtime
allocation may change. Both saved values must remain at their original settings.
Repeat the independent checks above and retain the evidence privately.

Two `dlpar` lines give operation, full SHA (or unavailable), outcome and cleanup.
Exit 0 requires two PASS results with cleanup=restored. Exit 2 means local refusal,
1 check failure and 130 interruption. FAIL or INTERRUPTED persists even after
verified restoration. SKIP means the next change never started. Cleanup is
not-needed before dispatch and unresolved until the original state is proven.

### Recover a resource change

Never rerun to recover. A lost reply or interruption can allow one automatic
reversal only after fresh evidence of the exact temporary effect. Stop on
missing output, unresolved cleanup or drift. Keep exclusive access and involve
the operator. Resolve outstanding operations before considering any write.
Repeat all identity, ownership, readiness and value checks against the private
record using the same approved deployment and profile. If both complete baselines
match and no operation remains pending, record restoration without writing.

Only if the operator confirms this run's completed increment, no restoration
attempt and fresh approval for reversal, use the same verified
`api.HMCClient(load_profile(PROFILE))` session pattern as the description pilot.
For the exact recorded temporary state call only the corresponding setter once,
`await api.set_lpar_processors(hmc, GUEST_UUID, api.LparResources(desired_procs=CPU),
system_name_or_uuid=SYSTEM_UUID, ownership_override=False)` or
`await api.set_lpar_memory(hmc, GUEST_UUID, api.LparResources(desired_memory=MIB),
system_name_or_uuid=SYSTEM_UUID, ownership_override=False)`, with the original
**running** value. Recheck both live and saved pairs even after reply loss.
Any uncertainty prohibits further writes and leaves recovery with the operator.

## Standalone SR-IOV logical port round trip

Use this #2637 check only with separate live approval. It gives no release
credit under ADR 0454. Qualification remains on hold. Use one exclusive
POWER9 8375-42A lab with HMC V10R3 M1060 under
[ADR 0056](adr/0056-evidence-bounded-sriov-logical-port-assignment.md).
Require full inventory visibility, working REST creation, stable inactive
guests with no pending jobs, and working SaveCurrentConfig. Confirm private
readback of the Ethernet profile field on this firmware. The procedure
expects one colon-separated port record with adapter, physical and logical
IDs in fields 2–4 and capacity in field 13. Check that layout before use.
Whether a fresh save persists this assignment must be proven during the run.

1. Stop on unresolved recovery. Prepare a clean checkout with `just setup`.
   Verify its deployed full SHA and installed facade. Check the existing
   profile, exact host, integer REST port, credentials, CA or pin, SSH route,
   known hosts and finite positive timeouts. Keep both transports verified.
   Remove GIT_ and HMC_ overrides, SSL_CERT_FILE, SSL_CERT_DIR,
   SSLKEYLOGFILE, HTTP_PROXY, HTTPS_PROXY and ALL_PROXY in any case.
2. Reserve exclusive access. Before connecting obtain explicit approval
   for that commit, profile, endpoint, system name and UUID, discovery,
   session and job traffic, inventory and the exact changes below. Require
   the approved unused guest name, a unique caller token, dedicated CPUs
   and memory in MiB, expected initial profile, fresh name and one approved
   free port with exact IDs and percentage. Confirm that the
   firmware supplies the guest name, UUID, number, role, inactive state,
   pending flag, default and description on scoped observations. Reject
   REST create refusals without falling back to the CLI. Do not use CI or a just recipe.
3. Before writing privately record that approval, the frame's partition
   and profile inventory, adapter and port locations, effective and saved
   assignments and available capacity. Use native lssyscfg and lshwres.
   Record recovery steps and arrange private observation of the generated
   guest and profile UUIDs, partition number, stamp and save job. Keep
   the window exclusive through final verification. Run once.

```sh
uv run --no-sync python scripts/check_sriov.py \
  --profile '<profile>' --hmc-host '<host>' --system '<system>' \
  --system-uuid '<uuid>' --lpar '<new-guest>' --caller '<token>' \
  --cpus '<count>' --memory-mib '<MiB>' --default '<initial-name>' \
  --fresh '<new-profile>' --adapter '<id>' --physical '<id>' \
  --logical '<uppercase-DRC>' --capacity '<percent>' --approve-write
```

The script creates and stamps an inactive disposable AIX/Linux guest,
assigns the free port dynamically, saves a fresh profile and clears only
that profile's proven assignment. The default stays empty. The effective
port must remain assigned until deletion removes the guest and its profiles.
The script checks the original port is free again. Four passes with
`cleanup=restored` and exit 0 are required. Exit 2 means local refusal,
1 means check failure and 130 means interruption. A missing, failed or
skipped result requires investigation even if cleanup succeeded.

After interruption or lost reply, do not rerun or repeat an uncertain
write. Retain exclusive access. Privately confirm operation completion
including the original job. Compare the exact guest UUID, number, name,
stamp, inactive state and profiles against the private record. Check the
effective owner and capacity separately from both saved values. Stop for
operator reconciliation on drift, uncertainty or unresolved work. Under
separate approval remove only this run's proven saved assignment and delete
only its confirmed idle guest. Recheck UUID absence, the original partition
and profile lists, sibling assignments and free port against baseline.
Never clear an existing assignment. Sequential observations cannot detect shared omissions or
transient changes between samples.

## Standalone scratch disk check

Use `scripts/check_scratch_disk.py` for #2638 under #2630. This is an
operator-approved expansion check under ADR 0454. Qualification remains on
hold. Neither implementation nor rehearsal grants hardware access or credit.

1. Use a clean prepared checkout and confirm its deployed full commit
   against the approved candidate. Secure exclusive access through recovery
   to the named system, running VIOS, volume group and owned, inactive
   disposable AIX or Linux client (`aixlinux`). Require full visibility,
   stable configuration, no pending changes and no prior uncertain submission.
   Set an explicit integer REST `port` in the named profile. Independently
   verify the exact host, REST port, effective SSH route and port, owner,
   TLS trust and SSH host key.
   Remove environment overrides including HMC, Git, proxy and TLS settings.
2. Privately record the approved commit, endpoint, names, UUIDs, partition IDs,
   ownership stamp and power states. Record volume group identities and disks
   across this VIOS with device IDs and capacities, full grouped SCSI mappings,
   REST client adapters and the native vSCSI inventory for both ends. Require
   no attachment to this client, no pre-existing orphan and fresh disk and
   target names. Reserve sufficient space in the approved exclusive group.
   Require synchronous operations, complete inline evidence including disk
   IDs and sizes, stable resource ETags and a lab where detach removes the
   new pair. If those conditions are unknown, stop before the run.
3. Get explicit approval for the precise resources, effects and cleanup.
   Arrange independent private observation of the create receipt, assigned
   disk device ID, mapping ID, backing, paired slots and operation completion.
   Record the recovery steps below outside Git. Run once from the checkout.

```sh
uv run --no-sync python scripts/check_scratch_disk.py \
  --profile '<profile>' --hmc-host '<host>' \
  --system '<system>' --system-uuid '<uuid>' \
  --vios '<vios>' --vios-uuid '<uuid>' \
  --lpar '<client>' --lpar-uuid '<uuid>' \
  --group '<volume-group>' --group-uuid '<uuid>' \
  --disk '<fresh-disk>' --capacity-mib '<whole-GiB-in-MiB>' \
  --target '<fresh-target>' --approve-write
```

The script requests create, map, exact detach and delete in order. It checks
the disk by device ID and size. Independent reads must restore the original
mapping, adapter and disk inventories. Keep the four short operation results
and observations private. Require exit zero, four PASS lines at that commit
and `cleanup=restored`. No other result establishes success.

### Scratch disk recovery

On missing output, interruption, a lost reply or a failed check, keep exclusive
control and stop. The script attempts bounded inspection after a submitted
write. Even `cleanup=unresolved-baseline` means only that the inventories
matched during inspection. It cannot prove that a lost operation has stopped. Do not replay the
command. Have the operator confirm completion and compare fresh HMC group
list and detail, grouped VIOS mappings, REST client adapters and native
`lshwres -r virtualio --rsubtype scsi` slots with the private record.
An already restored baseline requires no further writes.

If effects remain, obtain separate recovery authorization. Only a uniquely
recorded mapping for the created device, client and slots is eligible for
exact detachment. Recheck both adapter inventories and original mappings
before considering deletion of the exact new disk by its original group,
name, device ID and size. Stop for any drift, unknown identity, missing
receipt, possible attachment or residual adapter. Escalate for operator
resolution without orphan repair or ownership override. Verify the full
baseline again before releasing exclusivity.

## Standalone optical media check

Use `scripts/check_optical_media.py` for #2639 only with explicit operator
approval. This expansion under ADR 0454 gives no live authorization or
release credit. Qualification remains on hold.

1. Secure exclusive access through recovery. Confirm the clean deployed commit.
   Independently check the named profile, exact host, explicit REST port, SSH
   route and port, TLS trust, SSH host key and owner. Clear HMC, Git, proxy
   and TLS overrides. Reserve an owned inactive disposable AIX or Linux guest
   without vSCSI connections on an operating system with a running VIOS.
2. Require full, stable group and mapping evidence, one VIOS repository, an
   unused image name and optical target, no pending work, synchronous writes
   and known removal of both adapters. Check that media sizes can be reported
   exactly in GiB, with device IDs in repository and mapping. Require stable
   ETags between reads of an unchanged resource. Require one usable version,
   full group capacity and free space, disk and physical volume identities,
   repository size and existing image modes. When the VIOS reports its
   repository, it must agree with the group, including after deletion.
   Stop if uncertain.
3. Record privately the commit, approval, endpoint, names, UUIDs, partition IDs,
   power and ownership, group capacity, disks, physical volumes, repository
   size and media inventory with modes, mappings,
   native slots on both sides, REST client adapters and recovery steps.
   Arrange independent private observation of the File handle, upload completion,
   media device ID, mapping ID, backing and paired slots during the run.
4. Approve the exact targets, effects and cleanup. Verify capacity locally
   and on the VIOS. Use an approved HTTPS source on the profile's
   `iso_url_allowlist`, with an independently verified digest and byte count.
   Keep the single URL line in a private file outside Git without credentials
   or fragments. Protect temporary storage. Run once from the prepared checkout.

```sh
uv run --no-sync python scripts/check_optical_media.py \
  --profile '<profile>' --hmc-host '<host>' \
  --system '<system>' --system-uuid '<uuid>' \
  --vios '<vios>' --vios-uuid '<uuid>' \
  --lpar '<client>' --lpar-uuid '<uuid>' \
  --group '<group>' --group-uuid '<uuid>' --repository '<repository>' \
  --media '<fresh-name.iso>' --target '<fresh-target>' \
  --size '<bytes>' --sha256 '<lowercase-digest>' --approve-write < '<private-file>'
```

Require six PASS lines at the approved commit, `cleanup=restored` and exit
zero. Keep results private. The digest covers the download only. The check
verifies repository visibility and identity, mount, exact client mapping,
unmount, both adapter inventories and deletion.

### Optical media recovery

On interruption, missing output, lost reply or discrepancy, stop writes.
Do not rerun. Keep access exclusive and confirm operation completion privately.
The script attempts bounded inspection after a submission. Even
`unresolved-baseline` cannot rule out a late import. Unlike the normal release
in ADR 0177, the script refuses web File release on uncertain transfer or
visibility. Inspect possible retained File handles and temporary files.

Compare group capacity, disks and physical volumes, repository size and media
device IDs, sizes and modes. Free space can vary. Compare unfiltered VIOS mappings,
REST client adapters and native HMC vSCSI inventories on both ends with the
private baseline. If restored, make no further changes. Otherwise get separate
operator authorization. Do not infer ownership from a name or repeat a lost
upload. Only the confirmed new media and exact recorded client mapping can
qualify for cleanup. Verify unmount and both adapter baselines before considering
deletion. Escalate missing receipts, changed identities, orphan adapters or
retained effects to the operator. Verify the complete baseline before release.

## Standalone ordinary LPAR power cycle

Use this check for #2640 under #2630. Expansion approval does not authorize
hardware use. This procedure gives no release credit. Never run it from CI,
a `just` recipe or an automatic retry.

### Prepare the power check

1. Use `just setup` in a clean checkout. Confirm the full deployed SHA and
   imported `hmcpctl.api` match the approved commit. Verify the existing named
   profile's exact HMC host and explicit REST port, credentials, timeout bounds,
   trusted CA or pin, SSH route and host keys. Require verified TLS and SSH and
   `authorize_power_operations` enabled. Clear overrides in any letter case
   including `HMC_*`, `GIT_*`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `SSLKEYLOGFILE`,
   `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY`.
2. Obtain explicit approval for that deployment, profile, endpoint, exact frame
   and disposable AIX/Linux guest. Include native and REST reads, one ordinary
   activation with the normal boot configuration, passive capture and release
   probe, and one ordinary non-immediate shutdown without restart. Ensure the
   console is free and reserve exclusive access through recovery. The facade
   closes its sealed input and can use `rmvterm` for its own hold if needed.
   Require a guest prepared for this cycle, with no pending work or unresolved
   recovery. Do not change the guest to make it eligible.
3. With approval, read `lssyscfg -r sys -F uuid,name,state` and
   `lssyscfg -r lpar -m SYSTEM -F uuid,name,lpar_id,lpar_env,state,description`.
   Compare the operating frame, guest, full ownership description for this agent,
   numeric ID, UUIDs, parent and Not Activated state with HMC REST. Stop on
   discrepancies. Keep a private record outside Git of approvals, identities,
   SHA, baseline, recovery steps and operator contact. During the run retain
   original job IDs and outcomes from the HMC privately. Do not record console
   output or reference code contents.

### Run the power check once

Substitute shell-quoted approved values. The flag acknowledges prior approval.

```sh
uv run --no-sync python scripts/check_lpar_power.py \
  --profile PROFILE --hmc-host HOST --system SYSTEM --system-uuid SYSTEM_UUID \
  --lpar GUEST --lpar-uuid GUEST_UUID --approve-write
```

The check follows the original activation and shutdown jobs with `job.get`
and `job.wait`. Each must succeed and agree with independent native state,
first Running and finally Not Activated. While running, the latest reference
code must match a separate `lsrefcode -r lpar -m SYSTEM --filter lpar_names=GUEST
-n 1 -F lpar_name,time_stamp,refcode` observation. A moving row can stop the
check. Bounded passive capture requires the facade's independent release proof.
Repeat the identity and state checks and confirm completion privately.

Six lines report the scenario, operation, full SHA (or unavailable), outcome
and shared cleanup. PASS for get and wait covers the jobs checked so far.
SKIP means unreached. Exit 0 requires six passes and restored cleanup.
Exit 2 indicates local refusal, 1 failure and 130 interruption. Before the
first submission cleanup is not-needed. A dispatched cycle without complete
proof leaves cleanup unresolved.

### Recover a power check

Do not rerun or repeat an uncertain request. On failure the script attempts one
bounded native readback after dispatch. Off alone cannot settle an outstanding
job. On missing results, a lost reply, interruption or unresolved cleanup, retain
exclusive access and involve the operator. Using the approved endpoint and
private records, identify each attempted job in HMC history and confirm its
targets, effects and settlement. Confirm the console is released. Repeat the
native and REST comparisons above. Stop on conflicting evidence, pending work,
ownership drift or uncertainty about the hold. Do not take over a console.

If back at the baseline with no pending work, privately record verified recovery.
Only if the operator confirms this run's completed activation, an unchanged
running target, no previous shutdown attempt and fresh explicit approval, submit
one ordinary `await api.power_off_lpar(hmc, GUEST_UUID,
system_name_or_uuid=SYSTEM_UUID)` using the same verified profile and client.
Reconcile the original job, independently verify return to off and record
the result privately. Leave further recovery to the operator.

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
