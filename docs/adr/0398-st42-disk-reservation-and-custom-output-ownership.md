# 0398 — Reserve the ST42 disk and enforce custom output ownership at publication

## Status

Proposed for #2078. The campaign reserved this number for review.

## Context

ST42 accepts a fresh custom results destination and derives a sibling observations destination. Its released physical disk can outlive the process, checkout or destination that started the attempt. Other runner and profile procedures can publish files independently after their own preflight succeeds. [ADR 0341](0341-terminal-decommission-ledger-reclamation.md) preserves decommission provenance during retirement. The [netboot custody design](../workflow/specs/2026-12-02-netboot-evidence-custody.md) protects a fixed reserved directory. Neither specifies how to protect ST42's custom destinations across publishers.

## Decision

Place one durable current reservation per released PVID under the effective operating-system account's private journal directory. Bind each attempt to its release, current connection witness, original result and claimed output pair. The enabled legacy ST42 writer uses the same PVID interlock through its guarded transaction; a conflict refuses before storage submission. Archive a terminal record before allocating another attempt on the same disk. Only evidence associated with the original attempt can qualify for retirement.

Claim both custom outputs before the named arm starts. Persist a separate private marker for each leaf, bound to one claim token and pair, across replacement or omission of observations. Serialize claims and cooperating publishers with a lock on the output's parent directory, holding it across the ownership check and actual create, truncation or replacement. Check the file identity observed on the actual filesystem. A late diagnostics writer holds this lock only through ownership verification and open; a writer performing atomic replacement holds it through the replacement.

The producer alone measures storage submissions. The journal records their link to the release and the result; recovery checks both and independently verifies storage when a measured DELETE qualifies. Missing evidence preserves the reservation. The [ST42 recovery specification](../workflow/specs/2026-12-04-st42-reservation-recovery.md) defines the terminal cases.

## Consequences

A restart or changed process HOME cannot release a disk. A publisher that loses a race preserves the winning owner's evidence. Noncooperating processes with the same operating-system privileges remain outside the locking protocol. A process death during a multi-file claim or journal/result checkpoint can leave an unresolved attempt; the operator retains the evidence.

## Considered & rejected

- Fixed per-attempt output namespace — verified: issue #2078's acceptance criteria require protecting a custom destination against other publishers, including a profile diagnostic. Reserving only a fixed tree leaves that destination outside the protocol.
- Preflight-only exclusive creation — verified: at retained commit 59278e7e5, the activation runner opens `diagnostics.log` for truncation after creating the directory. Another invocation can claim the file between those two operations. Checking under the parent lock at publication closes that interval.
- Indexing the current reservation by process HOME or destination — verified: the #2078 restart criterion deliberately changes both and requires the outstanding disk attempt to remain discoverable. The effective account and released PVID persist across both changes.
