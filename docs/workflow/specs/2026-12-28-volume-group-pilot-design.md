# Standalone volume-group inventory pilot (#2631)

## Problem and scope

An operator needs one read-only check of `storage.list_volume_groups`, independently
runnable with an existing profile on one named VIOS. #2630 and #2631 govern this slice.
There is no shared framework or production API change. Existing facade/config/SSH
transport ownership stays unchanged; no caller migration or compatibility path is needed.
Operator-approved exclusions: live approval/runs and interruption/go-stop belong to
operator/#2633; description pilot #2632; expansion #2634–2642; checklist/policy #2643;
qualification #2279; publication/history #2280. No release credit or pilot-added retries.

## Interface and behavior

Run `uv run --no-sync python scripts/check_volume_groups.py --profile NAME
--system NAME --vios NAME --hmc-host HOST --approve-read` from a clean prepared checkout.
Each selector is an exact name. Host confirmation binds the approved endpoint to the
profile; no separate credentials or UUID arguments are needed. Reject case-insensitive
HMC_* and SSL_CERT_FILE/SSL_CERT_DIR overrides before loading the profile; password_env may
refer to an unrelated variable. Refuse TLS/SSH verification disabled in the profile.
Determine the full clean Git commit and verify the imported facade belongs to this
checkout. The explicit approval flag acknowledges prior operator authorization only.

Call public `get_system`, scoped `list_vios`, and `list_volume_groups` through
`hmcpctl.api`. Independently use existing SSH transport/authentication with native
`lssyscfg -r sys -F uuid,name` and scoped partition `uuid,name,lpar_id,lpar_env`.
Require one matching system and VIOS, matching REST UUIDs, VIOS environment and parent.
Require the unique positive native partition ID to equal the selected REST Resource
PartitionID (including its attributed scalar shape) before `viosvrcmd`: first `lsvg`,
then `lsvg NAME` for each listed group. Parse one volume-group name, PP SIZE, TOTAL PPs
and FREE PPs from each native result. Compare complete nonempty scoped names and
capacity/free MiB (native PP multiplication; facade GiB ×1024). Distinct valid facade
UUIDs are checked separately: native VG IDs are not HMC Atom UUIDs. Refuse duplicate
names/UUIDs, missing values, nonfinite/negative quantities, free greater than total,
malformed fields, command failure, unknown units and mismatches. Request bounded
native output including stderr and reject its labeled diagnostic section. Compare integral native MiB
exactly after the facade power-of-two conversion. No mutation or cleanup is needed.

Print only scenario, full tested commit (or unavailable), PASS/FAIL/INTERRUPTED and
cleanup=not-needed. Suppress raw exception/log details. Exit 0 only on comparison pass;
1 for failed checks, 2 for local preconditions, 130 for interruption. CLI usage errors
must not echo supplied identifiers. No raw results are written by the script.

## Failure model

- Actors/deployments: authorized local operator, clean prepared Git checkout, compatible
  HMC/VIOS supporting these native read fields; offline CI replaces external I/O.
- Assets/invariants: correct endpoint/parent/VIOS, authentication/trust, private output,
  complete inventory/capacity comparison and exact attribution.
- Accepted failures: concurrent hardware drift or unsupported native vocabulary causes
  failure when observed; sequential reads can miss changes between samples. This
  pilot has no release qualification or recovery authority. Operator-managed SSH
  settings can alter destination/route; prior operator review is required and
  native identity mismatch may be detected only after authentication/read.
- Covered elsewhere: explicit hardware approval and private manual evidence operator/#2633;
  release criteria #2643/#2279. Write interruption/recovery belongs to #2632/#2633.

## Threat model

- Trust boundaries: operator/environment/profile → connections; native and facade replies
  → parser/comparison; private errors → terminal.
- Untrusted parties: malformed remote responses and ambient overrides; operator/profile
  authorization, managed SSH settings and host trust provisioning are trusted
  preconditions. Preserve client-specific SSH configuration without inspecting,
  refusing or disabling it; another SSH client's resolution is not evidence.
- Controls: preconnection override rejection, endpoint confirmation, strict trust,
  shell quoting/name validation, bounded native outputs/timeouts, UUID/parent checks,
  safe constant result messages and captured library logs.
- Out of scope: compromised authenticated HMC, concurrent malicious local checkout edits,
  or forged operator approval; operator controls those boundaries.

## Validation

Paired offline tests mock profile, facade and native I/O for two synthetic labs with
unrelated names/UUIDs. Cover early preconditions, wrong targets/parents, incomplete or
duplicate inventories, native parser units/fields and capacities, transport errors,
interruptions, commit attribution and safe output. Demonstrate tests bite before green.
Run focused tests/static guards before commit, one final `just verify` and
`uv run --no-sync prek run --all-files` before publication; CI establishes amd64 legs.
The live procedure names clean deployment, exact approval and private evidence; no live step is executed by implementation or offline tests.

## Global constraints

Python >=3.11; use existing locked dependencies and named profile. No new dependency,
configuration format, shared runner, production change, live CI/just recipe or pilot-added retry.
Existing implicit REST-port fallback remains; approve its ports or set an explicit profile port.
