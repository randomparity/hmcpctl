# Offline qualification of a release window

## Scope

Issue #2277 implements [ADR 0461](../../adr/0461-release-window-handoff-and-evidence.md)
for the 45 operations in [ADR 0454](../../adr/0454-consumer-driven-release-verification.md).
The operator chooses the plan and separately owns the hardware window, restoration,
release and later history. No facade, catalog, package, publication or history change.

## Global Constraints

Python >=3.11, locked dependencies, no new packages. Linux amd64 CI covers 3.11–3.15.
Keep the named wrappers and format-1 plan and matrices. CI and tests stay offline.
Use only synthetic identifiers in fixtures. No raw results in Git or public output.

## Success

1. Preparation binds the named partition-profiles and lpar-netboot arms and their
   private mutation boundaries to the exact candidate. The former requires a
   LogicalPartition, explicit target, positive patch size and exclusive writer grant.
   ST77 uses the existing single-use external fixture directory and fixed results
   pair, authorized host, target, server and VIOS access. Recheck those inputs
   before launch. Keep executable and option selection in the runner.
2. The release runner passes --partition-lifecycle to live_profiles.py and
   --results-file to live_lpar_netboot.py. Use the same results path for recovery,
   filtered Markdown and JSON. Dry run starts no hardware process. Keep ST77 last,
   after the other selected arms and their recoveries.
3. ST46 retains both private outcomes and records the validated fresh scratch save
   only after the lifecycle restores its original baseline. ST77 records directed
   success after the existing job, Running, guest-grade and console-release checks.
   Keep the attempt and handoff bindings for independent recovery. The qualifier
   requires fresh-profile-saved and network-boot-started at their respective
   scenario and source arm, in addition to selected plan assertions.
4. Require interactive operation when executing ST77. Wait for the operator's
   private switch-restoration record before Running recovery on success. A failed
   arm, aborted confirmation or catchable interruption still reaches read-only
   recovery once the child is safe. Only after successful arm and recovery does
   the operator preserve console events, separately authorize and restore the
   inactive partition, and confirm readiness for the unchanged independent comparison.
   No automatic power-off, retries, baseline exceptions or implicit grants.
5. Exercise all 45 operations offline through source-backed scenarios and generated
   matrices. The inventory arm reads state and partition-specific reference codes
   directly, avoiding dependence on bare-CEC's unsupported variants. Use dedicated
   inventory for SR-IOV listings. A placeholder for a different group, a permanent
   list of unimplemented variants or a teardown with provably nothing left to do
   is diagnostic only. Actual skips and failures remain results. An exact expected
   refusal with independent readback proves a guard, separately from a successful
   upload or delete. Keep unknown, partial and wrong-candidate evidence blocking.
   Update the operator procedure with the supported route and required configuration.

## Failure model

- Actors and deployments — local operator at an interactive terminal, second operator
  controlling the boot server, trusted named scripts and offline CI with synthetic inputs.
- Assets — controlled writer interval, HMC identity, exclusive target and evidence
  custody, private network/console data, recoverability and attributable qualification.
- Accepted failures — operator delay holds the terminal under operator custody.
  Host loss, SIGKILL or an unreaped child can prevent recovery. These never qualify
  and require independent manual recovery under the existing live runbook.
- Covered elsewhere — operator and #2279 own deployment checks, hardware admission,
  configuration freeze and restoration. #2280 owns tag and publication. ADR 0454
  governs exact-commit coverage. A synthetic pass supplies no hardware evidence.

## Threat model

- Added boundaries — local terminal acknowledgement and release dispatch to the
  two existing named arms. Accept explicit responses from an interactive session.
  EOF, negative input and cancellation hold the window. Neither terminal response
  replaces private testimony, independent recovery or a clean baseline.
- Widened boundaries — private fixture, writer and VIOS settings enter authorization.
  Use existing strict parsers, canonical private paths, fresh destinations, fixed
  argument lists and exact equality with reviewed inputs. Keep detailed phase logs
  private. Use generic errors and filtered evidence outside that boundary.
- Actors — treat plans, returned data, stale files and operator mistakes as untrusted.
  Retain existing schema, scenario, result, assertion, SHA and cleanup checks.
  Trust the local account and checkout to keep authorized inputs unchanged while
  the named scripts execute, and the operator to supply truthful attestations.
- Outside this deployment — hostile code under the runner account, compromised
  HMC or boot server and fabricated custody testimony require independent controls.
  The offline qualifier verifies attributed evidence, without authenticating people.

## Validation

Use offline native-profile and directed-boot fixtures including failed witnesses,
recording-site and guard tests, a synthetic candidate exercising the 45-operation
plan through actual projection and qualification, and a simulated window with
real argument and phase routing. Test authorization drift, stale outputs, aborted
handoffs, incomplete recovery, wrong commit, missing assertions and baseline drift.
Run repository doc checks, just verify and all-files prek before delivery.
