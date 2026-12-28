# Prove the storage targets before writing and qualifying

## Problem

ST0 takes the first partition UUID it finds and discards the group reads that select a
VIOS. ST40 can then use a cached system UUID. A passing cycle alone cannot establish
which targets the run used. [Issue #2607](https://github.com/randomparity/hmcpctl/issues/2607)
implements the target check in [ADR 0463](../../adr/0463-release-evidence-reuse.md).

## Global Constraints

Use Python 3.11 or later, existing dependencies and exact names. Compare validated HMC UUIDs
case-insensitively and preserve their spelling on requests. Use sanitized offline tests only.

## Selection and evidence

For the one-cycle routes `storage-core` and `storage-attach`, ST0 records the named system
and its complete partition list beside the existing scoped partition probe and VIOS list.
Retain ownership fields from the two new reads. Omit unrelated resource details to limit
growth within the 16 MiB reader limit. Larger final reports still fail qualification.
Keep group listings used for selection in the private baseline, bound to VIOS UUID and
partition number. Start a new record even for a sole VIOS, which needs no group lookup.
Keep the shared VIOS selector and its holds for unresolved resources.

Before ST40 starts a cycle, replay this run's ST0 reads against its configuration and
selected artifacts. Use the existing REST inventory checks for exact names, unique partition
identities, UUID aliases, parent claims and roles. Reject fleet-only
parent envelopes on scoped entries. Require the probe and its saved copy to
agree with the listed client. For several VIOSs require one successful listing per server
and exactly one holder of the configured group. Listing order has no meaning.
A failed check skips ST40 without a disk write. Keep the applied-client and disk guards.

Run the same comparison on raw results before matrix projection. Emit only the existing
filtered fields. Independent implementations of the rule could disagree about a target.
Recovery can still inspect interrupted or earlier files. The full two-cycle route,
physical disk checks and ST42 history policy are unchanged.

## Failure model

- Actors and deployments include a local operator, the storage runner and offline qualifier.
- Assets include the selected hardware, pending resources and private identifiers.
- Accepted failures include conservative refusal on incomplete inventories. A fresh run
  needs fresh authority and recovery still applies.
- Other owners include #2603 for route selection and #2608 for saved ST3 and ST40 payloads.

## Threat model

- New reads cross the existing HMC boundary. No new entry point or grant is needed.
- Trust the operator's configuration and file custody. Treat replies and saved data as fallible.
- Check scoped identity evidence at both gates. Report a generic refusal outside private results.
- A compromised HMC or wholesale replacement of trusted files is outside the operator model.

## Success

A scripted release run and attach run can still complete and recover. Reordering the VIOSs
or changing UUID case preserves the choice. Missing, ambiguous, inconsistent or misparented
target evidence blocks the write or the qualification at the affected gate.
