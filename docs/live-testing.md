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

## Read-only LPAR readiness

This stage of #2635 checks an unused name or an inactive control guest. It gives no
permission to contact hardware, create a guest or qualify a release. Resolve
outstanding recovery first. Repeat these checks immediately before creation.

1. Use a separate clean checkout prepared with `just setup`. Confirm the deployed
   commit and imported facade. Privately obtain approval for that commit, named
   profile, endpoint, system name and UUID, chosen target and reads below.
   Confirm full visibility and a stable system with at least one partition,
   one partition profile and one virtual Ethernet adapter across the system.
   Review the effective SSH route and settings for this account before
   authentication. Identity checks happen after login. Keep TLS and SSH host-key
   verification enabled. Require an explicit profile REST port and finite positive
   HTTP and SSH timeouts. Remove `GIT_*`, `HMC_*`, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
   `SSLKEYLOGFILE`, `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` in any letter case.
2. For an approved unused name, substitute exact quoted values. The flag
   acknowledges prior read approval.

   ```sh
   uv run --no-sync python scripts/check_lpar_lifecycle.py \
     --profile '<profile>' --hmc-host '<profile-host>' --system '<system-name>' \
     --system-uuid '<system-uuid>' --lpar '<unused-name>' --approve-read
   ```

3. The facade and native `lssyscfg` must agree on the system, logical partitions
   and VIOS separately. An unused name must be free in both populations.
   Approve two REST lookups by exact system name in either mode. Each must
   return a fresh detail at the approved UUID in operating state. The entry ID,
   supplied system UUID, direct metadata ID and system links must agree.
   Each detail must report one positive `ConfigurableSystemMemory` limit in MiB.
   The limits must match. Sparse summaries, fallback searches and ambiguous
   details cannot establish readiness. Agreement grants no write permission.

   Include both additional system-wide SSH reads in the approval. The script
   checks partition profiles (`lssyscfg -r prof`) before virtual Ethernet adapters
   (`lshwres -r virtualio --rsubtype eth --level lpar`). Each row must match a
   partition name and ID together. Profile names and adapter slots must each
   be unique within that partition. Require slots 1–65535, nonzero unicast MACs
   (12 hex digits), port VLAN IDs 1–4094 and nonempty switch names. Invalid CSV,
   missing fields or an empty inventory stop the check. Sequential reads can
   miss changes and hidden resources. No baseline is saved. Keep evidence private.
4. The result reports the commit when available. Exit 0 means sampled agreement,
   1 a failed read or comparison, 2 a local refusal and 130 interruption.
   `cleanup=not-needed` refers to resources. A lost logoff response can leave
   a session until timeout. Stop on failure and reconcile privately with the operator.

### Prepared guest alternative

Use the same prerequisites and system-wide checks. Obtain separate approval
for an **existing** inactive AIX/Linux guest, its exact name and UUID, and
the additional reads below. Replace `--lpar` with both control selectors.

```sh
uv run --no-sync python scripts/check_lpar_lifecycle.py \
  --profile '<profile>' --hmc-host '<profile-host>' --system '<system-name>' \
  --system-uuid '<system-uuid>' --control-lpar '<guest-name>' \
  --control-uuid '<guest-uuid>' --approve-read
```

Approve the ID-filtered native `lssyscfg -r lpar` detail, scoped REST listing
and guest detail, profile feed and detail, and client network adapter feed.
The name, UUID, ID, type, inactive state, description and default profile must
agree. Require an existing description containing only the ownership stamp for
the profile's agent ID (default `hmcpctl`) and optional caller stamp.
Require one matching profile under this guest and no virtual Ethernet adapters
on it. Other partitions must still provide the system-wide Ethernet evidence.
The script expects complete XML replies including an empty adapter feed.
If either profile reply reports a profile type, both must report the same
type. Misplaced identities and embedded guest or profile records stop the
check. Unrelated processor configuration is outside this check.
Conflicts, partial pages, missing evidence and reported pending work stop the
check. Reconcile failures privately. Success samples the control guest only.
It grants no permission to create or delete a guest, including this one.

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
