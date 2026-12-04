# ST42 reservation and independent recovery

## Selection and authority

The private `vg-lifecycle` wrapper selects exactly ST0 and ST42. It takes the configured managed system and the explicitly released VIOS, disk alias, PVID and run-only group through the existing release validator. With all four release settings empty it records a disabled run with owned output receipts. Partial or invalid settings fail before contact. A warning about an earlier pending group cannot authorize a fresh run. Existing default, `storage` and `vg-if-match` selections keep their established behavior. Preflight identifies the selected release, possible writes, both fresh output destinations and the independent recovery entry. Preflight cannot reserve a disk or authorize later execution.

The effective settings, REST endpoint, negotiated port, TLS source and served SSH identity come from the existing ST42 session admission contract. Run the #2070 producer through its current signature with the admitted native client and synchronous checkpoint callback. Recovery checks the saved witness with `pin_for_recovery` before either terminal disposition. When observations are needed it reopens the pinned native endpoint, checks `RecoveryConnection.agrees`, and uses `served_inventory` and the existing read-only identity operations. Credential files, fallback selection, SSH transport and trust evaluation continue to have one implementation. Persist only the nonsecret witness.

## Ownership and publication

Before ST0, claim the fresh result and derived observations paths in their private parent directory. The pair has one owner token, established under an OS directory lock by exclusive file creation and synchronization. Retain the link between that claim and the matching named attempt. A failed second creation can remove only files this claim created and still owns. On process death between writes, surviving evidence must be preserved and reported. Exclude the journal directory from output destinations. A disabled run can own the files without claiming a disk.

Resolve the journal root from the effective account's OS record. Require a private, trusted directory independent of process HOME, checkout, result path or group name. Lock by canonical PVID. At named ST42 entry acquire the disk lock, verify no outstanding attempt, obtain the endpoint witness and durably reserve a new attempt before the first storage inventory. Save the attempt ID with its release, source, canonical original result and output claim. An outstanding attempt blocks another PUT even after process restart, changed HOME or delayed appearance of the group. Archive a terminal receipt before reusing the current per-disk slot. Keep the original files and the association with the archive.

All participating writers enforce ownership at the operation which changes a file. Hold the same parent-directory lock across inspection and create, truncate or replace for generic results, observations, private named outputs and profile publishers. This includes creation of the activation diagnostics file after its directory was admitted. A publisher that checked before the claim must recheck under the lock. Resolve the actual filesystem entry, including equivalent case spellings on case-insensitive volumes, and existing physical path aliases; preserve ordinary distinct files on case-sensitive volumes. Report an inaccessible destination as uncertain. Limit the concurrency guarantee to cooperating repository publishers under the same operating-system account.

## Durable evidence and recovery decision

The #2070 transport owns method counts. Its checkpoints supply the exact release, baseline target and identities, group receipt, source and stage before the corresponding native effect. The account journal owns the attempt and its disposition. The original result records the same attempt and producer outcome. Preserve unknown counts and incomplete evidence explicitly. Flush journal state before a checkpoint returns, then checkpoint the linked report. A crash or publication failure between those operations can leave disagreement; recovery must report uncertainty and retain the claim. Never infer a dispatch from an intention or from a later inventory.

| Original evidence on the matching reserved attempt | Independent recovery |
| --- | --- |
| Completed pre-write producer result, known zero PUT/POST/DELETE, no created group, compatible checkpoint and intact source | Record a pre-write disposition. |
| Create submitted or possible, with zero or unknown DELETE; missing or conflicting evidence for a required dispatch | Keep the reservation outstanding, regardless of later empty inventories. |
| Known one PUT, zero POST and one DELETE, pinned group receipt and compatible delete-intent journal, including a lost DELETE response | Read group **and** disk inventories independently through pinned native and served sources. Only matching target, baseline, backing identities and absence of the owned group qualify as restored. |
| Ambiguous selection, source, path, token, archive or inventory; unrelated competing group | Preserve evidence, identify the affected result and return unresolved. |

Verify the original result, output claim and current or archived journal together. A stored terminal disposition cannot independently certify another attempt. Repeated recovery remains read-only on storage and may update only the matching journal disposition. Print original failed checks even when independent restoration succeeds. For a caught interruption after a measured DELETE, independent inventories may establish restoration and retire the reservation, while the original partial report still makes the command exit unresolved. For an interruption before a measured DELETE, preserve the reservation. A complete failed run with independently restored storage can report restoration without labeling the original checks successful. A fresh output path cannot cause recovery to retry create, extend, reduce or delete.

## Historical and shared recovery

Use bounded reads and validate the actual report structure, selected group/tasks, producer stages and shapes of persisted results. The default selection contains task 24's ST29–34 and task 25's ST35 and other actual child rows. Match these to their parent producers rather than accepting an arbitrary row number. Distinguish existing legacy named storage reports and the new exact ST0/ST42 selection even if the group marker or tasks are damaged. An absent standard history file is harmless only after establishing absence. Errors opening an existing registered worktree or report retain its path in the uncertainty diagnostic.

For a pre-create inventory refusal, check the ordered inventory rows and the actual runner serialization contract. A missing value or JSON null in a passing inventory row cannot certify a refusal. A genuine recorded inventory failure and producer refusal summary can establish that the producer stopped, even with truncation of an unrelated field. Where the proof depends on parsing a truncated value, it is incomplete. Disabled and no-target skips must meet their distinct producer conditions. A legacy pending-group warning, missing or incompatible evidence, selection conflict or ambiguous naming keeps an unresolved verdict.

Combine independent recovery findings. If storage history is ambiguous, still execute the legacy read-only pending-group check when its inputs are available. ST58/ST65 can prove their own pre-effect skip but cannot erase another selection error. Ordinary filenames with genuine receipts retain success. A conventional storage filename which names an incompatible receipt retains uncertainty, including on case-insensitive storage.

## Offline verification and boundaries

Use the existing native HTTP inventory and authorized served CLI fixtures through the ordinary runner, named wrapper, preflight and standalone recovery entry. Capture actual writes, inventory reads and final exit. Exercise completed all-zero and interrupted pre-write attempts separately, true terminal zero DELETE, unknown dispatch, delayed create visibility, submitted DELETE with lost response, changed native or served identity, unchanged neighbors, archive replay and independently established restoration. Check zero storage writes during recovery. Real producer documents must cover full default, legacy failed cleanup, ST58/ST65 pre-effect exits, malformed PASS inventory and a genuine failed read beside a truncated value.

Use separate processes and real files for an alternate HOME, changed output, inaccessible registered report, concurrent pair claims, waiting ordinary and profile writers, case-equivalent destinations and interruption between publications. Assert original bytes, owner token and association with the disk journal survive. Corrupt or incomplete evidence can require operator intervention; there is no automated force-release path. Hardware acceptance belongs to #2042 and positive two-disk membership to #2046.

## Failure model

**Actors and deployments**

- An operator runs the named wrapper, ordinary runner, preflight or standalone recovery from a checkout under one OS account. Concurrent sessions and registered worktrees may select different HOME or output paths.
- Programmatic calls, subprocesses and waiting profile publishers can enter the same writers. The storage test fixture supplies an OS account lookup in offline tests. Production resolves the real effective account.

**Invariants and assets at stake**

- A released PVID has at most one outstanding attempt. An uncertain PUT or DELETE cannot cause a second write.
- Every terminal disposition belongs to exactly one attempt, release, binding and original report. Preserve the current or archived journal, both owned files and neighboring storage.
- A success report requires every applicable check. Independent observations cannot turn an original partial or failed test into a passing test.

**Accepted failure classes**

- A crash between journal and result writes can require operator intervention. Retaining the outstanding reservation bounds the consequence to an unavailable test disk.
- A read or lock failure can prevent starting or retiring an attempt. Report the affected file or disk without changing evidence; availability yields to ownership.
- Local storage must support durable same-directory publication, OS file locking and account identity resolution. Refuse when the required primitive or trust cannot be established.

**Covered elsewhere**

- #2070 owns the exact native mutation boundary and measured counts. The merged #2077 session and credential work owns REST/SSH source pinning and credential loading.
- #2042 owns live one-disk acceptance and #2046 owns live two-disk membership evidence. Existing recovery arms own their own observations and verdicts.

## Threat model

The operator controls the released target; the local OS, effective account, trusted filesystem and authenticated HMC define the trust roots. Stale or damaged historical documents, conflicting HMC responses, other ordinary same-account publishers and path aliases can all contradict the current selection. A worker's earlier preflight supplies no authority to write later.

| Boundary | Input and actor | Control and failure disclosure |
| --- | --- | --- |
| Added release admission | Operator settings and named result destination | Validate explicit release, freshness and private location at entry. Return field or path diagnostics without echoing credentials. |
| Added account journal | Untrusted existing records, stale locations and a concurrent invocation | Resolve the effective account, use the checked private location and per-PVID lock, validate the attempt/release/path/output owner on every terminal transition, and synchronize durable records. Report uncertainty with the affected location. |
| Added producer receipt | Producer checkpoint, measured method counts, group receipt and bound source | Bind intents to one reservation; require exact source, stages, types and counts. Preserve unknowns. Never serialize a credential, session token or raw command response into the journal. |
| Widened publication | Operator-selected paths, waiting ordinary writers and profile diagnostics | Under the parent lock, resolve actual entry identity, validate claim token, prohibit journal destinations and refuse before truncating or replacing any other owner's file. |
| Widened historical admission | Reports and worktree registrations across the account | Bound reads; validate producer selection and serialized shapes; reject ambiguous linked records and unreadable locations. Name the affected report without rendering its contents. |
| Widened independent recovery | Saved target/connection and current native/served observations | Use the current credential loader and pinned witness before disposition; expose only the existing read-only inventory operations, compare both views with the reserved baseline, and preserve original failure and partial indicators. |

Privileged filesystem tampering, a malicious actor acting with the same OS identity and deliberately bypassing repository writers, and failures of the OS locking/durability guarantees are outside this cooperating-publisher protocol. The supported recovery path detects inconsistent evidence and does not issue compensating storage writes. Public CLI/MCP authorization and preexisting session trust remain under their existing owners.

[ADR 0398](../../adr/0398-st42-disk-reservation-and-custom-output-ownership.md) records the custom-output and per-disk ownership decision. [ADR 0341](../../adr/0341-terminal-decommission-ledger-reclamation.md) establishes provenance-preserving retirement for decommission ledger rows. The [netboot custody specification](2026-12-02-netboot-evidence-custody.md) establishes exclusive admission for a fixed netboot directory. ST42 additionally needs durable protection of custom sibling destinations and the per-PVID reservation across separate sessions.
