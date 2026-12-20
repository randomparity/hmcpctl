# Release evidence after an interrupted hardware window

[ADR 0463](../../adr/0463-release-evidence-reuse.md) sets the decision for #2340.
This specification maps it to the checks that must pass before the procedure changes.

## Global constraints

Preserve the exact tag commit and consumer coverage. Keep raw records and deployment
details private. Offline checks use sanitized fixtures and cannot authorize hardware work.

## Group coverage

The [audit](https://github.com/randomparity/hmcpctl/issues/2339#issuecomment-7889981527)
maps 45 operations to 46 operation/scenario pairs and 58 required assertions. Power-on
has two scenarios. Each DLPAR operation needs seven assertions. Count requirements from
the frozen plan. Raw step totals cannot establish coverage.

Keep each witness below with its independent checks. Move extra exercises to separate
integration tests with their own recovery. Remove a duplicate only after proving that
its witness and safety reads survive. Update the route, ordered checks and expectations
together in #2342 and #2343. A blocking skip is a failed reduction.

- **round2** keeps ST1 inventory, ST4/10 description change and restoration, and ST12
  job identity with ST8's real job. Move diagnostics and ST14 provisioning (#2322).
  Remove duplicate ST2/3 reads only where safety permits.
- **network** keeps ST2 switch identity and ST9 Ethernet add, undo and applied-state
  readback (#2324). Bind the switch and VLAN. Move optional FC, label and other writes.
- **lpar-config** keeps ST39 inactive changes, no-op, refusal, pending boot order and
  running memory and CPU changes with restoration and recovery receipts (#2327).
  Require active RMC on the guest. Move unrelated rename tests.
- **storage** keeps ST3 inventory and ST40 create, map, refusal, detach and delete.
  Verify applied client, mappings, adapters and free space. Move the second attach
  cycle with its ordered checks. Keep physical disk tests separate (#2328, #2331).
- **vmedia** keeps ST18 ISO upload/list and ST19 blank-media mount, mapping, refusal,
  unmount and delete (#2084, #1533). Move repository lifecycle and ST20 optical boot.
- **sriov** keeps assignment, ownership, capacity, unassignment and independent
  profile and effective-port cleanup (#2318). Move the second cycle only if one
  preserves those checks. Assume neither guest traffic nor shared networking.
- **dedicated** moves ST29 adapter and logical-port reads with physical-parent
  checks to read-only inventory. Move partition and slot changes out of core,
  removing the free-slot dependency here and in ST41 (#916).
- **lpar-power** keeps ST41 direct create and owner, firmware activation, console
  release, shutdown and verified absence (#1392). Move the second partition's
  provision, disk and slot cycle with its extra checks.
- **logical-workflow** keeps ST73 provisioning, mapping inspection, protected handoff,
  power with the change and decommission. Share VIOS, storage and VLAN checks.
  Direct activation cannot prove the workflow.
- **partition-profiles** keeps ST46 fresh save on reserved inactive scratch, terminal
  job, contained readback, guarded deletion and recovery receipt. Keep overwrite
  standalone (#1867, #2332, #2333).
- **lpar-netboot** keeps ST77 directed job, intended guest witness, console release
  and both restoration stages. Check service availability, restoration capability and
  operator readiness early and again at use. Ordinary activation cannot qualify.

## Acceptance checks for the revised procedure

**#2341 — Recovery.** Exercise the netboot arm and handoff with a pre-acceptance
outage and the isolated replacement case from ADR 0463. Refuse that shortcut with
an accepted switch, missing saved MAC, possible submission, lost custody, contradictory
receipts, drift or unproven isolation. Retain first-use and disk protections.

**#2342 — Evidence.** In `scripts/run_release_window.py`, preserve each group's
records through interruption, including the independent comparison when safe.
Keep capture failures visible. Generate filtered matrices and readable evidence from
original records outside the candidate using `scripts/hardware_matrix.py` and
`scripts/live_test_evidence.py`. Check custody, recovery and baseline agreement
independently of matrix validity. Reject missing or mismatched receipts.

**#2343 — Selection.** Show retained groups, remaining work, reasons, selected
resources, limits and approvals in the dry run. Reject stale grants and recheck
identity immediately before writes. Qualification and tag binding must agree on the
complete plan, even for a subset execution. Reject missing, repeated, partial,
contradictory or ineligible group evidence and failed, skipped or unattributed
required outcomes. Preserve checks for unmapped negative rows and ST39/46 receipts.
Revalidate before binding. A passing subset alone cannot qualify.

**#2344 — Portability and replay.** Run identical test code, scenarios and assertions
against two compatible offline deployments. Change only private configuration and
simulated replies between runs. Vary connection and trust settings,
systems, names, IDs, VIOS order, storage, network, media, boot provider, image paths
and guest signals. Resolve unique targets under their parents. Check capacity, slots,
ownership, topology and reachability independently of names and VLAN numbers.
Diagnose missing capabilities, ambiguity and stale identities before mutation.
Require a distinguishable interactive image and proof of the intended guest boot.
Refuse incompatible signals even if the partition reaches Running.

Replay ten eligible groups followed by a late service outage. Expect only ST77 to
run again after safe recovery and fresh approval. Vary shared dependencies and expect
dependent groups to rerun. Change the candidate and expect zero reuse. Exercise
transport loss around a write, disk or ownership mismatch, malformed job replies,
product failure and missing coverage. Verify the holds in ADR 0463. Compare full and
interrupted paths against the audit for groups, repeated writes, operator decisions,
configuration and test edits, and elapsed time including evidence processing. Separate
measurements, estimates and unknowns.

Update [live testing](../../live-testing.md) and the [release procedure](../../development.md)
with the tested steps and handoff to #2279. Preserve clean setup, CI and local gates.
Keep intended coverage in the candidate changelog. Reserve Verified claims and filtered
matrix links for qualified release notes. Keep operator-only annotated tagging, clean
tagged build, changelog, version, wheel and sdist checks before tag push, separate
publication authority and later reviewed history against the tested SHA (#2280).

## Failure model

- **Actors and deployments** — maintainers and operators of the authorized HMC,
  VIOS and boot-service window, plus offline reviewers and CI.
- **Invariants and assets at stake** — exact coverage, traceable failures, private
  records, explicit authority, protected hardware and recoverable assignments.
- **Accepted failure classes** — conservative repeats after safe reconciliation when
  independence is unknown. The fresh grant bounds their cost.
- **Covered elsewhere** — #2341–#2344 own implementation and offline proof.
  #2279 owns live validation and #2258 owns the release.
