# Live hardware access

The previous live-test runner, recovery scripts and release qualification commands
have been retired. Historical procedures in decision records and design documents
are for reference only. This checkout provides no procedure for live mutations or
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
