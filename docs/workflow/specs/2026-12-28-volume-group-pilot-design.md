# Standalone volume-group inventory pilot (#2631)

## Problem and scope

One read-only file compares `storage.list_volume_groups` with native observations
on one explicit VIOS, using an existing profile. #2630/#2631 and the operator's
[redesign decision](https://github.com/randomparity/hmcpctl/issues/2631#issuecomment-8157116765)
govern this slice. Use native names, remove the numeric-ID conversion completely,
and preserve the public arguments and short safe result. No framework or production
change. Existing facade/config/SSH transport ownership stays; no caller migration.
Live approval/runs and interruption/go-stop belong to operator/#2633; description
#2632; expansion #2634–2642; checklist/policy #2643; qualification #2279;
publication/history #2280. No release credit, compatibility path or pilot retries.

## Interface and behavior

Run `uv run --no-sync python scripts/check_volume_groups.py --profile NAME
--system NAME --vios NAME --hmc-host HOST --approve-read` in a clean prepared checkout.
Names match exactly. Host confirmation binds the profile setting to the approval;
no credentials or UUID arguments are added. Reject HMC, TLS CA/key-log and proxy
environment overrides before profile loading. Reject Git overrides before commit
attribution. An unrelated existing password_env variable is allowed. Require TLS
and SSH host-key verification, a full clean Git commit and this checkout's facade.
The flag acknowledges prior operator approval; it does not grant hardware access.

Use public `get_system` and scoped `list_vios` for the named system and VIOS.
Require one readable matching VIOS, valid UUIDs and the expected system parent.
Independently use existing profile SSH transport for `lssyscfg -r sys -F uuid,name`;
compare that system UUID before reading scoped `uuid,name,lpar_env` partition rows.
Parse each physical line as one strict CSV record, validate UUID uniqueness and
require one exact VIOS name/UUID with role vioserver. Run native `viosvrcmd -m SYSTEM
-p VIOS_NAME -c ...` using quoted explicit names: first `lsvg`, then `lsvg NAME`.
The facade inventory receives the verified VIOS and system UUIDs. The script does
not inspect REST raw PartitionID or a native numeric-ID column.

The native name selector is documented in the P10/P11 command references
(`docs/refs/hmc-commands-p11/commands/viosvrcmd.md:17,42`) and
[IBM's command page](https://www.ibm.com/docs/en/power9/8335-GTX?topic=commands-viosvrcmd).
It removes the flattened-XML identity bridge; no replacement transport is needed.
Name resolution occurs when a command runs, within the sequential sampling limit.

Require complete nonempty equal group-name sets and distinct valid facade UUIDs;
native VG identifiers are not HMC Atom UUIDs. Read one supported native VOLUME GROUP,
PP SIZE, TOTAL PPs and FREE PPs field in its documented line/column boundaries.
Multiply PP counts by MiB, verify displayed products and compare exactly with facade
GiB ×1024. Reject missing/duplicate identities, absent/nonfinite/negative capacities,
free above total, malformed required fields, unknown units and observed disagreement.
Native reads are bounded and include stderr. Command failures, labeled stderr and
facade free-space diagnostics fail; unrelated detail stdout is not interpreted.

Print only scenario, full tested commit or unavailable, PASS/FAIL/INTERRUPTED and
cleanup=not-needed. Suppress private errors/logs and argument values. Exit 0 only
for comparison pass, 1 for failed checks/reads, 2 for local preconditions and 130
for interruption. The script writes no raw capture and performs no cleanup mutation.

## Failure model

- Actors/deployments: authorized local operator, clean prepared checkout, compatible
  HMC/VIOS with supported native fields; offline CI replaces external boundaries.
- Assets/invariants: approved endpoint/parent/VIOS, authentication/trust, private
  output, complete sampled membership/capacity agreement and exact attribution.
- Accepted failures: sequential samples can miss intervening changes, including
  name reassignment; unsupported vocabulary fails closed. Unrelated detail stdout
  is not interpreted. No atomicity, release qualification or recovery guarantee.
  Operator-managed SSH settings may alter destination/route; prior review is
  required and native mismatch can first appear after authentication/read.
- Covered elsewhere: operator/#2633 own hardware approval/private evidence and
  go-stop; #2632/#2633 write interruption/recovery; #2643/#2279 release criteria.

## Threat model

- Boundaries: operator/environment/profile → transports; remote identity/capacity
  records → validation/comparison; private errors → constant public result.
- Untrusted inputs: ambient connection/trust/Git overrides and malformed remote
  records. Operator authorization, managed SSH settings and host provisioning are
  trusted preconditions. Preserve normal client-specific SSH configuration without
  inspecting, refusing or disabling it; another client's resolution is not proof.
- Controls: override rejection, profile host confirmation, normal trust checks,
  UUID/name/role/parent agreement, quoting, bounded reads and private-error boundary.
- Out of scope: compromised authenticated HMC, forged approval and malicious edits
  of the running checkout; operator controls those boundaries.

## Validation

One paired module replaces profile, facade and native I/O for two distinct labs.
Retain guards, wrong-target/role/parent, UUID-shaped names, quoting, malformed CSV,
complete group membership, exact units/capacities, diagnostics, interruption,
attribution and privacy proof. Remove tests solely for the unused numeric bridge.
Add equal-sized different-name inventory rejection before detail reads; remove its
set guard deliberately, observe failure, restore. Isolate a matching VIOS name
and role with a different native UUID and verify bypassing that guard fails.
Assert exact native name routes.
Focused tests and static guards precede commits. Required final gates remain one
`just verify` and `uv run --no-sync prek run --all-files`, with CI for hosted targets.
No live execution. Human procedure/ADR prose receives link/consistency checks,
not manufactured prose assertions. The approved dated ADR 0454 exception remains.

## Global constraints

Python >=3.11; existing locked dependencies, profile and transports only. No new
configuration, framework, production API, live CI/just recipe or pilot retry.
Existing implicit REST-port fallback remains subject to the operator's approval.
