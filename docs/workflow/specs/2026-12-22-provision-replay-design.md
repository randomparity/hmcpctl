# Provisioning replay for #2397

## Problem

A disk name can recur on another backing type. Reading the wrong partition
after an interruption can make a write look complete or safe to retry.
The journal already carries typed targets and, after creation, a guard.
Use those facts before trusting a name.

## Scope and success

C1–C3 refer to [the issue scope](https://github.com/randomparity/hmcpctl/issues/2397#issuecomment-7973489813).
Keep the decision in provisioning. A global change to the journal would
require knowledge of unrelated effect formats. Checking only open effects
would miss receipts consumed when a workflow continues.

- **C1.** Match the effect kind and target label. Compare the system against
  the resolved request on continuation, the partition against the guard and
  the VIOS against the storage request. Before a guard exists, use the
  recorded system target for creation lookup only after comparing it with
  the resolved saved selector. Preserve the existing name,
  ownership, physical I/O and ledger checks. Reject a conflicting guard,
  observation or saved identity before dependent writes.
- **C1.** Require a unique usable adapter on the requested VLAN for network
  reconciliation. Check the disk group, exact backing kind and name, and
  mapping client. Read attributed names by kind. Hold ambiguous backing
  evidence. Preserve the stronger inline device and job checks.
  Require one media repository and an unambiguous named upload and mount.
  For boot, compare the recorded adapter and storage identities as well as
  the existing MAC, paths, slot and boot order.
- **C2.** Parse target wrappers separately. Apply [ADR 0469](../../adr/0469-resource-uuid-ownership.md)
  to raw UUIDs. Preserve request and inventory spelling on the wire and
  existing lowercase keys in new receipts. Reuse equivalent saved targets
  verbatim. Keep exact profile names, journal schema, effect kinds and digest
  inputs. Remove the 42 provisioning sites from the temporary inventory.
- **C3.** Exercise offline replay and observe both classifications and write
  counts. Test mixed case, invalid UUIDs, wrong targets, names and kinds,
  duplicate or missing evidence, persisted keys and request spelling.

## Failure model

- Actors and deployments — local CLI, MCP and library operators recovering
  interrupted provisioning against an HMC.
- Invariants and assets — keep the original system, LPAR and VIOS, avoid
  duplicating writes, retain readable journal and ledger evidence.
- Accepted failure classes — a pause for inspection when evidence is
  inconclusive costs a manual check and preserves the existing recovery path.
- Covered elsewhere — journal admission and ledger lookups (#2396), shared
  client mapping reads (#2423), reconfiguration (#2398), decommission (#2399).

## Threat model

- Boundaries — existing operator inputs, local operation records and HMC
  observations enter provisioning. No added or widened boundary.
- Actors — authorized operators supply selectors. Trust the local engine
  for request binding. Treat observed and retained IDs as unverified.
- Controls — existing access policy and request digest, typed target checks,
  validated UUID comparisons and exact non-UUID evidence. Unreadable client
  evidence for a candidate mapping holds recovery. A genuine absence retains
  its existing classification. Report bounded failures without adding raw data.
- Outside scope — access policy changes, storage format migration and live
  execution fall outside #2360. Existing lower-level protocol readers own XML.

## Global Constraints

Python >=3.11, amd64 CI on Python 3.11–3.15. Use existing dependencies and
offline fixtures. Preserve exact names and request spelling. No public API
or persisted format changes.
