# Standalone owned-LPAR description pilot (#2632)

## Problem and scope

One standalone file exercises facade `lpar.get_description` and `lpar.set_description`
under #2630/#2632, with a procedure and offline tests. The frozen
[scope](https://github.com/randomparity/hmcpctl/issues/2632#issuecomment-8158975114)
and relayed operator approvals govern this slice. Existing facade/config/SSH/UUID
ownership stays; no shared runner, import from the inventory pilot, production
change, dependency, configuration format or recovery engine. Operator/#2633 own
live approval, runs, interruption demonstration and go/stop; #2634–2642 expansion,
#2643 checklist/policy, #2279 qualification, #2280 publication/history. No release credit.

## Interface and behavior

Run `uv run --no-sync python scripts/check_lpar_description.py --profile NAME
--system NAME --system-uuid UUID --lpar NAME --lpar-uuid UUID --hmc-host HOST --approve-write`.
Require exactly one of each resource argument, including repeated identical values.
The flag acknowledges prior operator approval, one exclusive writer, a disposable
owned scratch LPAR, no unresolved or in-flight earlier writes, and a private record
of full commit, endpoint/route, identities, entire original field, exact temporary
field and recovery steps before invocation. No file argument or private output.

Use a clean prepared checkout and its imported facade. Reject Git attribution,
HMC, TLS CA/key-log and proxy environment overrides before connecting; allow an
existing unrelated password_env. Confirm profile host and TLS/SSH verification.
Preserve SSH configuration. The operator reviews the actual client's effective
route/settings before approval; another client's resolution is not proof. Existing
implicit REST-port fallback also requires prior approval of both permitted ports.

At each observation, resolve the explicit system and LPAR names through the facade,
require valid UUIDs, exact names, approved system/LPAR UUIDs and system parent. Independently
compare native `lssyscfg -r sys -F uuid,name` and scoped partition
`uuid,name,lpar_env,description` CSV records. Reject missing/duplicate/malformed
identities, wrong roles and successful stderr. The scratch partition must be
`aixlinux` or `os400`. Do not auto-select or allow ownership override. Facade description
and write calls use the supplied approved UUID spellings throughout; never replace
the pinned system UUID with a later same-name system's UUID.

Compare direct field text with the facade read, removing only its final record LF.
Require printable ASCII accepted by the existing description write validator, one
leading ownership stamp matching the profile's effective agent, and at most one
well-formed immediately following caller segment. Preserve that exact prefix.
Reject a previous pilot marker anywhere in the baseline. The temporary plain text
is `hmcpctl description pilot ` followed by the first 12 hexadecimal digits of the
full tested commit; its expected entire field is the unchanged prefix, one space
and that text. Before the first write, reject an entire original or composed
temporary field longer than 128 ASCII characters with cleanup=not-needed. Never
truncate or normalize the original, prefix, caller or whitespace. Results and
private records retain the full commit. The operator pre-records that complete value. Repeat the
identity/field observation immediately before writing and require the same original.

Set only the plain text through the facade without override. Check returned full
text and independently observe the entire expected field, including owner/caller.
Mark cleanup unresolved before dispatch. Verified success or an exception/cancellation
from the write call enters cleanup: take one fresh complete observation and restore
only if it is this expected temporary field on the same approved system and owned UUID. Send the
original complete field without override, then independently compare the entire
original. A lost reply still fails the check even if cleanup is observed restored.
Bounded observations can resolve a lost reply; no write retry occurs. Observing the
original after an uncertain temporary write leaves cleanup unresolved because a late
write may follow. A returned-text discrepancy or post-write verification drift or
unreadability is terminal: no later sample can authorize another automatic write.
No rerun on uncertainty. Preserve INTERRUPTED/130 if cancellation and cleanup failure coincide.

Print one constant safe result for each operation: full tested SHA or unavailable,
PASS/FAIL/INTERRUPTED and cleanup=not-needed/restored/unresolved. Suppress dependency
logs, argument values and raw exceptions. Exit 0 only after the complete round trip
and cleanup pass; 1 check failure, 2 local precondition failure, 130 interruption.

## Failure model

- Deployments: authorized local operator, prepared clean checkout, compatible HMC,
  existing named profile, exclusively held disposable owned scratch LPAR; offline
  tests replace external I/O. Prior private records and route review are prerequisites.
- Invariants: approved endpoint/system/UUID, exact sampled description/owner/caller,
  restorable baseline, no overwrite after observed drift, private diagnostics.
- Accepted limits: observations and writes have no compare-and-set. A concurrent
  writer or late uncertain write invalidates the exclusive-writer premise. Same-commit
  temporary markers are not globally unique; unresolved earlier writes prohibit reuse.
  Abrupt process death/second interruption may leave cleanup unresolved. Operator
  recovery uses pre-recorded values and fresh complete observations; no automatic restart.
- Covered elsewhere: operator/#2633 own live proof and separate interruption demonstration;
  qualification and release policy remain with #2279/#2643. No supported live execution here.

## Validation and constraints

One paired test module covers two synthetic profiles with different names and UUIDs,
exact lookup/write arguments, repeated targets, malformed records, wrong ownership,
unrestorable fields, drift, lost replies, interruptions and failed cleanup. External
facade/profile/native/subprocess boundaries are replaced, not comparison logic.
Focused tests must first fail with the missing implementation; deliberately remove
the cleanup current-value guard and repeated-target guard after green, observe their
specific tests fail, then restore. Human procedure prose gets link/consistency review.
Required final checks are `just verify`, then `uv run --no-sync prek run --all-files`,
and hosted CI. Python >=3.11; existing locked dependencies, profile and transports only.
Separate security review is unavailable under the recorded operator exception;
security: needs-attention, no separate scan/verdict/artifact. Remaining reviews apply.


## Pilot field-limit repair (#2646)

The [repair scope](https://github.com/randomparity/hmcpctl/issues/2646#issuecomment-8164114359)
and operator approval supersede only the former full-SHA temporary payload. HMC
HSCLC474 rejected an oversized temporary field at
`f333390c71894808c54da02a1cad25a39a13449a`; the original was independently
confirmed intact. Keep the existing pilot flow and ownership helper unchanged:
compose the shorter marker in `check`, then check both complete field lengths
before changing cleanup state or dispatching a write. No owner transition is needed.

The selected local repair preserves all owner/caller bytes and exact restoration.
Keeping the full SHA would continue exceeding the observed limit; shortening any
other field would violate the approved preservation requirement. No new public
interface, dependency, ADR, runner, recovery procedure or release evidence follows.
The 12-digit marker is attribution text, not a unique run identifier; exclusive
access and the existing prior-marker guard remain required.

Validation adds both-lab synthetic tests with a nonuniform 40-digit SHA: an
88-character prefix plus the separating space and 38-character payload totals 127;
independent original and temporary field boundaries accept 128 and reject 129
without writes. Boundary originals preserve trailing spaces. A valid 64-character
caller still passes grammar validation but may make the composed field too long;
literal `[stderr]` text remains acceptable while actual native stderr is rejected.
Keep existing drift, lost-reply and restoration tests. Remove the 12-digit slice
and each length comparison in turn to prove the new tests fail, then restore.
The procedure specifies the same composition and preflight limits. Human prose
gets consistency/link review, not string-snapshot tests. No hardware runs here.
